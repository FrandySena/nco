"""Ventana principal de escritorio PyQt6 para Salacio."""

from __future__ import annotations

import json
import html
import hashlib
import math
import re
import sys
import threading
import tempfile
import uuid
import copy
from datetime import datetime
from pathlib import Path
from typing import Any

from PyQt6.QtCore import QAbstractAnimation, QEasingCurve, QEvent, QObject, QPoint, QPropertyAnimation, QSettings, QSize, Qt, QThread, QTimer, QVariantAnimation, QUrl, pyqtSignal
from PyQt6.QtGui import QCursor, QDragEnterEvent, QDropEvent, QImage, QKeyEvent, QKeySequence, QPixmap, QShortcut, QTextCursor, QTextDocument
from PyQt6.QtWidgets import (
    QAbstractSpinBox,
    QApplication,
    QComboBox,
    QDialog,
    QFileDialog,
    QGraphicsOpacityEffect,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QSystemTrayIcon,
    QTabWidget,
    QScrollArea,
    QSplitter,
    QStackedWidget,
    QTextEdit,
    QFrame,
    QVBoxLayout,
    QWidget,
)
from PyQt6.QtMultimedia import QAudioInput, QMediaCaptureSession, QMediaFormat, QMediaRecorder, QMediaDevices
from PyQt6.QtMultimedia import QAudioOutput, QMediaPlayer

from app.api.service import SalacioService
from app.core.attachments import AttachmentError, ClipboardImageSource, DocumentSection, ProcessedAttachment, build_attachment_context, MAX_FILES, MAX_FILE_BYTES, MAX_TOTAL_BYTES, MAX_IMAGE_BYTES, MAX_IMAGE_PIXELS, MAX_IMAGE_DIMENSION, MAX_IMAGE_TOTAL_BYTES, SUPPORTED_EXTENSIONS, validate_attachment_paths
from app.core.orchestrator import AgentEvent, ContextBudgetError, _sanitize_history, fit_messages_to_context
from app.core.permissions import ApprovalRequest
from app.core.voice import SpeechSynthesisWorker, TranscriptionWorker

from .settings_dialog import SettingsDialog
from .projects_dialog import ProjectsDialog
from .extensions_dialog import ExtensionsDialog
from .icons import application_icon, icon as svg_icon
from .theme import CRIMSON_DARK_STYLESHEET
from .shortcuts import SHORTCUTS, shortcuts_for
from .message_widgets import (
    ClickableImage, CodeSyntaxHighlighter, ImageViewer, MessageCard, RichTextBlock,
    StreamingBuffer, _format_markdown_html, _read_scaled_image, _rounded_pixmap,
)
from app.core.orchestrator import build_system_prompt, estimate_context_tokens


_SLASH_COMMANDS = (
    {
        "name": "/status",
        "description": "Consultar CPU, RAM, discos, red, batería y tiempo encendido.",
        "icon": "activity",
    },
    {
        "name": "/clima",
        "description": "Consultar el clima actual y el pronóstico; sin ubicación usa Santo Domingo.",
        "icon": "weather",
    },
    {
        "name": "/speedtest",
        "description": "Medir descarga, subida y latencia de Internet bajo demanda.",
        "icon": "activity",
    },
    {
        "name": "/modo",
        "description": "Consultar el modelo activo.",
        "icon": "activity",
    },
    {
        "name": "/modo normal",
        "description": "Cambiar al perfil Ministral 3 8B.",
        "icon": "activity",
    },
    {
        "name": "/modo pro",
        "description": "Próximamente: asigna un modelo con capacidad de razonamiento en Configuración.",
        "icon": "activity",
    },
    {
        "name": "/exit",
        "description": "Cerrar Salacio y liberar el modelo local y sus recursos.",
        "icon": "close",
    },
)


def _key_event_matches(event: QKeyEvent, sequence: str) -> bool:
    """Compare one key event with a portable shortcut without consuming editor keys."""
    if not sequence:
        return False
    expected = QKeySequence(sequence).toString().casefold().replace("control", "ctrl")
    actual_key = QKeySequence(event.key()).toString().casefold()
    if actual_key == "return":
        actual_key = "enter"
    if expected == "return":
        expected = "enter"
    expected = expected.replace("+return", "+enter")
    modifiers = event.modifiers()
    actual_parts = []
    if modifiers & Qt.KeyboardModifier.ControlModifier:
        actual_parts.append("ctrl")
    if modifiers & Qt.KeyboardModifier.AltModifier:
        actual_parts.append("alt")
    if modifiers & Qt.KeyboardModifier.ShiftModifier:
        actual_parts.append("shift")
    if modifiers & Qt.KeyboardModifier.MetaModifier:
        actual_parts.append("meta")
    actual_parts.append(actual_key)
    return "+".join(actual_parts) == expected



def _markdown_to_speech_text(text: str) -> str:
    """Convert Markdown to readable prose without speaking its formatting syntax."""
    document = QTextDocument()
    document.setMarkdown(text or "")
    value = document.toPlainText()
    value = re.sub(r"[ \t]+", " ", value)
    value = re.sub(r"\n{3,}", "\n\n", value)
    return value.strip()



def _decode_tool_payload(message: dict[str, Any]) -> dict[str, Any] | None:
    content = str(message.get("content", ""))
    start = content.find("{")
    if start < 0:
        return None
    try:
        payload, _end = json.JSONDecoder().raw_decode(content[start:])
    except (json.JSONDecodeError, TypeError):
        return None
    return payload if isinstance(payload, dict) else None


def _metric(value: Any, suffix: str = "") -> str:
    if value is None:
        return "No disponible"
    return f"{value}{suffix}"


def _standard_speedtest_report(payload: dict[str, Any] | None) -> str:
    payload = payload or {}
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    metrics = data.get("metrics") if isinstance(data.get("metrics"), dict) else data
    complete = bool(payload.get("ok"))
    error = str(payload.get("error") or "SPEEDTEST_FAILED")
    summary = str(payload.get("summary") or "No se recibieron resultados completos.")
    connection_lost = error == "NO_INTERNET_CONNECTION" or "Sin conexion a internet" in summary
    download = metrics.get("download_mbps")
    upload = metrics.get("upload_mbps")
    ping = metrics.get("ping_ms", data.get("latency_ms"))
    state = "Completada" if complete else "Sin conexion a internet" if connection_lost else "Parcial" if any(x is not None for x in (download, upload, ping)) else "No completada"
    return "\n".join([
        "## Prueba de velocidad",
        "Resultado de Speedtest.net:",
        "",
        "| Métrica | Resultado |",
        "|---|---:|",
        f"| Descarga | {_metric(download, ' Mbps')} |",
        f"| Subida | {_metric(upload, ' Mbps')} |",
        f"| Ping | {_metric(ping, ' ms')} |",
        f"| Estado | {state} |",
    ])


def _standard_status_report(data: dict[str, Any], speedtest: dict[str, Any] | None) -> str:
    battery = data.get("battery") if isinstance(data.get("battery"), dict) else None
    speed = data.get("internet_speed_test") if isinstance(data.get("internet_speed_test"), dict) else None
    partial_metrics = {}
    if speedtest is not None:
        speed_data = speedtest.get("data") if isinstance(speedtest.get("data"), dict) else {}
        partial_metrics = speed_data.get("metrics") if isinstance(speed_data.get("metrics"), dict) else {}
        speed = speed_data if speedtest.get("ok") else None
    connected = bool(data.get("network_link_connected")) and not (
        speedtest and speedtest.get("error") == "NO_INTERNET_CONNECTION"
    )
    current_rate = f"↓ {_metric(data.get('network_download_mbps'), ' Mbps')} · ↑ {_metric(data.get('network_upload_mbps'), ' Mbps')}" if connected else "Sin conexion a internet"
    rows = [
        ("CPU", f"{_metric(data.get('cpu_percent'), '%')} · {data.get('cpu_cores_logical', '?')} núcleos"),
        ("RAM", f"{_metric(data.get('system_ram_used_gb'), ' GB')} / {_metric(data.get('system_ram_total_gb'), ' GB')} ({_metric(data.get('system_ram_percent'), '%')})"),
        ("Disponible", _metric(data.get('system_ram_available_gb'), " GB")),
        ("Disco C:", f"{_metric(data.get('disk_c_free_gb'), ' GB')} libres ({_metric(data.get('disk_c_used_percent'), '%')} usado)"),
    ]
    if battery:
        rows.append(("Batería", f"{_metric(battery.get('percent'), '%')}{' · cargando' if battery.get('plugged_in') else ''}"))
    if data.get("uptime_hours") is not None:
        rows.append(("Tiempo encendido", _metric(round(float(data["uptime_hours"]), 1), " h")))
    lines = [
        "## Estado del sistema",
        f"Actualizado {_metric(data.get('timestamp'))}.",
        "",
        "| Recurso | Resultado |",
        "|---|---:|",
        *(f"| {name} | {value} |" for name, value in rows),
        "",
        "### Internet",
        "| Métrica | Resultado |",
        "|---|---:|",
        (f"| Estado | Conectada · {_metric(data.get('network_interface_type'))} |" if connected else "| Estado | Sin conexion a internet |"),
        f"| Transferencia actual | {current_rate} |",
    ]
    if speed:
        lines.extend([
            f"| Speedtest | Descarga {_metric(speed.get('download_mbps'), ' Mbps')} · Subida {_metric(speed.get('upload_mbps'), ' Mbps')} · Ping {_metric(speed.get('latency_ms'), ' ms')} |",
        ])
    elif not connected or (speedtest and speedtest.get("error") == "NO_INTERNET_CONNECTION"):
        lines.append("| Speedtest | Sin conexion a internet |")
    elif speedtest:
        lines.append(
            f"| Speedtest | Descarga {_metric(partial_metrics.get('download_mbps'), ' Mbps')} · "
            f"Subida {_metric(partial_metrics.get('upload_mbps'), ' Mbps')} · "
            f"Ping {_metric(partial_metrics.get('ping_ms'), ' ms')} |"
        )
    else:
        lines.append("| Speedtest | Sin medir |")
    return "\n".join(lines)


class SlashCommandPopup(QFrame):
    """Small non-activating suggestion window shown above the composer."""

    command_chosen = pyqtSignal(str)

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setObjectName("SlashCommandPopup")
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setStyleSheet(
            "QFrame#SlashCommandPopup { background:#15161C; border:1px solid rgba(255,255,255,.10); "
            "border-radius:10px; }"
            "QListWidget#SlashCommandList { background:transparent; border:0; outline:0; padding:4px; }"
            "QListWidget#SlashCommandList::item { border-radius:7px; margin:1px; }"
            "QListWidget#SlashCommandList::item:selected { background:#1C1D25; }"
        )
        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(0)
        self.list_widget = QListWidget(self)
        self.list_widget.setObjectName("SlashCommandList")
        self.list_widget.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.list_widget.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.list_widget.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.list_widget.itemClicked.connect(self._choose_item)
        layout.addWidget(self.list_widget)
        self._commands: list[dict[str, str]] = []
        self.hide()

    def set_commands(self, commands: list[dict[str, str]]) -> None:
        self._commands = commands
        self.list_widget.clear()
        for command in commands:
            item = QListWidgetItem()
            item.setData(Qt.ItemDataRole.UserRole, command["name"])
            item.setSizeHint(QSize(300, 62))
            self.list_widget.addItem(item)
            row = QWidget(self.list_widget)
            row.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            row_layout = QHBoxLayout(row)
            row_layout.setContentsMargins(10, 7, 10, 7)
            row_layout.setSpacing(10)
            icon_label = QLabel()
            icon_label.setPixmap(svg_icon(command["icon"], "#B7B9C5", 19).pixmap(19, 19))
            icon_label.setFixedSize(22, 22)
            row_layout.addWidget(icon_label, alignment=Qt.AlignmentFlag.AlignTop)
            text_layout = QVBoxLayout()
            text_layout.setContentsMargins(0, 0, 0, 0)
            text_layout.setSpacing(2)
            name_label = QLabel(command["name"])
            name_label.setStyleSheet("color:#F0F0F4; font-weight:650; background:transparent;")
            description_label = QLabel(command["description"])
            description_label.setWordWrap(True)
            description_label.setStyleSheet("color:#A8AAB6; font-size:11px; background:transparent;")
            text_layout.addWidget(name_label)
            text_layout.addWidget(description_label)
            row_layout.addLayout(text_layout, stretch=1)
            self.list_widget.setItemWidget(item, row)
        self.setMinimumWidth(280)
        self.setFixedHeight(min(4, len(commands)) * 62 + 12)
        self.list_widget.setCurrentRow(0 if commands else -1)

    def selected_command(self) -> str | None:
        item = self.list_widget.currentItem()
        return str(item.data(Qt.ItemDataRole.UserRole)) if item is not None else None

    def move_selection(self, step: int) -> None:
        count = self.list_widget.count()
        if count:
            row = self.list_widget.currentRow()
            self.list_widget.setCurrentRow((row + step) % count)

    def _choose_item(self, item: QListWidgetItem) -> None:
        command = item.data(Qt.ItemDataRole.UserRole)
        if command:
            self.command_chosen.emit(str(command))


class PromptTextEdit(QPlainTextEdit):
    """Campo de entrada: Enter envía, Shift+Enter inserta salto de línea."""

    submit_requested = pyqtSignal()
    image_paste_requested = pyqtSignal(object)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.slash_popup: SlashCommandPopup | None = None
        self.slash_key_handler = None
        self.send_key_sequence = QKeySequence("Enter")

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.matches(QKeySequence.StandardKey.Paste):
            mime = QApplication.clipboard().mimeData()
            if mime.hasImage():
                image = QApplication.clipboard().image()
                if not image.isNull():
                    self.image_paste_requested.emit(image.copy())
                    event.accept()
                    return
        if self.slash_popup is not None and self.slash_popup.isVisible():
            if event.key() == Qt.Key.Key_Down:
                self.slash_popup.move_selection(1)
                event.accept()
                return
            if event.key() == Qt.Key.Key_Up:
                self.slash_popup.move_selection(-1)
                event.accept()
                return
            if event.key() == Qt.Key.Key_Escape:
                if self.slash_key_handler is not None:
                    self.slash_key_handler("dismiss", None)
                event.accept()
                return
            if event.key() in (Qt.Key.Key_Tab, Qt.Key.Key_Return, Qt.Key.Key_Enter) and not (
                event.modifiers() & Qt.KeyboardModifier.ShiftModifier
            ):
                if self.slash_key_handler is not None:
                    self.slash_key_handler("complete", self.slash_popup.selected_command())
                event.accept()
                return
        if _key_event_matches(event, self.send_key_sequence.toString()) and not (event.modifiers() & Qt.KeyboardModifier.ShiftModifier):
            event.accept()
            self.submit_requested.emit()
            return
        super().keyPressEvent(event)



class ConversationChatPage(QWidget):
    """Conversation-owned scroll area so switching chats never rebuilds its scrollbar."""

    layout_ready = pyqtSignal()
    continuation_requested = pyqtSignal(str)

    def __init__(self, conversation_id: str, parent=None) -> None:
        super().__init__(parent)
        self.conversation_id = conversation_id
        self.scroll_area = QScrollArea(self)
        self.scroll_area.setObjectName("ChatView")
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.viewport().setStyleSheet("background-color:#0D0E12;")
        self.content = QWidget()
        self.content.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        self.layout = QVBoxLayout(self.content)
        self.layout.setContentsMargins(8, 8, 8, 8)
        self.layout.setSpacing(8)
        self.layout.addStretch(1)
        self.scroll_area.setWidget(self.content)
        page_layout = QVBoxLayout(self)
        page_layout.setContentsMargins(0, 0, 0, 0)
        page_layout.addWidget(self.scroll_area)
        self.scroll_button = QPushButton("↓ Ir al final", self.scroll_area.viewport())
        self.scroll_button.setObjectName("ScrollBottomBtn")
        self.scroll_button.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.scroll_button.hide()
        self.context_line = QFrame(self.scroll_area.viewport())
        self.context_line.setFixedHeight(2)
        self.context_line.setStyleSheet("background:#D83B46; border:0;")
        self.context_line.setToolTip("Contexto estimado de la conversación")
        self.context_line.hide()
        self.continue_button = QPushButton("Continuar en otro chat", self.scroll_area.viewport())
        self.continue_button.setObjectName("ContinueChatBtn")
        self.continue_button.clicked.connect(lambda: self.continuation_requested.emit(conversation_id))
        self.continue_button.hide()
        self.message_widgets: dict[int, MessageCard] = {}
        self.rendered_ids: set[int] = set()
        self.pending_card: MessageCard | None = None
        self.streaming_card: MessageCard | None = None
        self.follow_bottom = True
        self.programmatic_scroll = False
        self.scroll_user_generation = 0
        self.manual_scroll_pending = False
        self.scroll_sync_pending = False
        self.scroll_anchor_value = 0
        self.scroll_user_generation_at_sync = 0
        self.scroll_animation: QPropertyAnimation | None = None
        self.rendered = False
        self.scroll_sync_deferred = False

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self.layout_ready.emit()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self.layout_ready.emit()


class ConversationSearchDialog(QDialog):
    """Search every conversation and show one newest-first result per chat."""

    def __init__(self, conversations: list[tuple[str, str, str]], parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Buscar conversaciones")
        self.setMinimumSize(520, 420)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("Busca una palabra o frase en el título y los mensajes."))
        self.query_edit = QLineEdit()
        self.query_edit.setPlaceholderText("Buscar en todos los chats")
        self.results = QListWidget()
        self.results.setObjectName("ConversationSearchResults")
        self.results.setWordWrap(True)
        self.results.itemDoubleClicked.connect(self.accept)
        layout.addWidget(self.query_edit)
        layout.addWidget(self.results, 1)
        self.count_label = QLabel()
        layout.addWidget(self.count_label)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.open_button = QPushButton("Abrir chat")
        self.open_button.setObjectName("PrimaryBtn")
        self.open_button.clicked.connect(self.accept)
        self.close_button = QPushButton("Cerrar")
        self.close_button.clicked.connect(self.reject)
        buttons.addWidget(self.close_button)
        buttons.addWidget(self.open_button)
        layout.addLayout(buttons)
        self._conversations = conversations
        self.query_edit.textChanged.connect(self.refresh_results)
        self.results.currentItemChanged.connect(
            lambda current, _previous: self.open_button.setEnabled(current is not None)
        )
        self.open_button.setEnabled(False)

    def refresh_results(self, query: str) -> None:
        self.results.clear()
        query = query.casefold().strip()
        if not query:
            self.count_label.setText("Escribe para buscar.")
            self.open_button.setEnabled(False)
            return
        for conversation_id, title, matching_text in self._conversations:
            if query not in title.casefold() and query not in matching_text.casefold():
                continue
            excerpt = next(
                (line.strip() for line in matching_text.splitlines() if query in line.casefold()),
                title,
            )
            if len(excerpt) > 220:
                start = max(0, excerpt.casefold().find(query) - 70)
                excerpt = ("…" if start else "") + excerpt[start:start + 220].strip() + "…"
            item = QListWidgetItem(f"{title}\n{excerpt}")
            item.setData(Qt.ItemDataRole.UserRole, conversation_id)
            item.setTextAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            item.setSizeHint(QSize(0, 58))
            self.results.addItem(item)
        self.count_label.setText(f"{self.results.count()} chats encontrados")
        self.open_button.setEnabled(self.results.count() > 0)
        if self.results.count():
            self.results.setCurrentRow(0)

    def selected_conversation_id(self) -> str | None:
        item = self.results.currentItem()
        return str(item.data(Qt.ItemDataRole.UserRole)) if item else None


class AgentWorker(QThread):
    """Hilo de ejecución del agente para no bloquear la interfaz gráfica."""

    event_received = pyqtSignal(object)
    finished_turn = pyqtSignal(str)
    approval_needed = pyqtSignal(object, object, object)
    failed_turn = pyqtSignal(str)
    cancelled_turn = pyqtSignal()

    def __init__(self, service: SalacioService, conv_id: str, prompt: str, persist_user: bool = True, attachment_paths: list[str] | None = None, clipboard_images: list[tuple[str, QImage]] | None = None) -> None:
        super().__init__()
        self.service = service
        self.conv_id = conv_id
        self.prompt = prompt
        self.persist_user = persist_user
        self.attachment_paths = list(attachment_paths or [])
        self.clipboard_images = list(clipboard_images or [])
        self.cancel_event = threading.Event()

    def request_cancel(self) -> None:
        self.cancel_event.set()

    def _ask_approval_blocking(self, req: ApprovalRequest) -> bool:
        done = threading.Event()
        holder: dict[str, bool] = {"approved": False}
        self.approval_needed.emit(req, done, holder)
        done.wait()
        return holder["approved"]

    def run(self) -> None:
        try:
            images = []
            for name, image in self.clipboard_images:
                buffer = QBuffer()
                buffer.open(QBuffer.OpenModeFlag.WriteOnly)
                if not image.save(buffer, "PNG"):
                    raise ValueError("No se pudo codificar la imagen pegada.")
                images.append(ClipboardImageSource(name, bytes(buffer.data())))
                buffer.close()
            self.service.set_approval_callback(self._ask_approval_blocking)
            answer = self.service.run_message(
                conversation_id=self.conv_id,
                user_text=self.prompt,
                cancel_event=self.cancel_event,
                on_event=lambda ev: self.event_received.emit(ev),
                persist_user=self.persist_user,
                attachment_paths=self.attachment_paths,
                clipboard_images=images,
            )
            self.finished_turn.emit(answer)
        except Exception as exc:  # keep the selected files and prompt available for correction/retry
            if self.cancel_event.is_set():
                self.cancelled_turn.emit()
            else:
                self.failed_turn.emit(str(exc))


class ModelSwitchWorker(QThread):
    """Loads and verifies a model profile without blocking the desktop UI."""

    progress = pyqtSignal(str)
    switch_completed = pyqtSignal(object)
    switch_failed = pyqtSignal(str)

    def __init__(self, service: SalacioService, profile_name: str) -> None:
        super().__init__()
        self.service = service
        self.profile_name = profile_name

    def run(self) -> None:
        try:
            info = self.service.switch_model(self.profile_name, on_progress=self.progress.emit)
        except Exception as exc:
            self.switch_failed.emit(str(exc))
        else:
            self.switch_completed.emit(info)


class TaskCenterDialog(QDialog):
    """Compact view of persisted background processes and scheduled automations."""

    def __init__(self, service: SalacioService, parent=None) -> None:
        super().__init__(parent)
        self.service = service
        self.setWindowTitle("Procesos y automatizaciones")
        self.setMinimumSize(620, 460)
        layout = QVBoxLayout(self)
        self.tabs = QTabWidget(self)
        self.process_list = QListWidget(self.tabs)
        self.automation_list = QListWidget(self.tabs)
        for widget in (self.process_list, self.automation_list):
            widget.setWordWrap(True)
            widget.setTextElideMode(Qt.TextElideMode.ElideRight)
            widget.setSpacing(6)
            widget.setUniformItemSizes(False)
        self.tabs.addTab(self.process_list, "Procesos")
        self.tabs.addTab(self.automation_list, "Automatizaciones")
        self.tabs.currentChanged.connect(self._update_action_states)
        self.process_list.itemSelectionChanged.connect(self._update_action_states)
        self.automation_list.itemSelectionChanged.connect(self._update_action_states)
        layout.addWidget(self.tabs)

        process_actions = QHBoxLayout()
        self.process_action_buttons: list[QPushButton] = []
        for label, action in (("Pausar", "pause"), ("Reanudar", "resume"), ("Cancelar", "cancel")):
            button = QPushButton(label)
            button.setMinimumHeight(36)
            button.clicked.connect(lambda _checked=False, selected=action: self._control_process(selected))
            process_actions.addWidget(button)
            self.process_action_buttons.append(button)
        layout.addLayout(process_actions)

        automation_actions = QHBoxLayout()
        self.automation_toggle = QPushButton("Pausar / reanudar")
        self.automation_toggle.setMinimumHeight(36)
        self.automation_toggle.clicked.connect(self._toggle_automation)
        self.automation_history = QPushButton("Historial")
        self.automation_history.setMinimumHeight(36)
        self.automation_history.clicked.connect(self._show_automation_history)
        self.automation_delete = QPushButton("Eliminar")
        self.automation_delete.setMinimumHeight(36)
        self.automation_delete.clicked.connect(self._delete_automation)
        automation_actions.addWidget(self.automation_toggle)
        automation_actions.addWidget(self.automation_history)
        automation_actions.addWidget(self.automation_delete)
        layout.addLayout(automation_actions)

        footer = QHBoxLayout()
        refresh = QPushButton("Actualizar")
        refresh.clicked.connect(self.refresh)
        close = QPushButton("Cerrar")
        refresh.setMinimumHeight(36)
        close.setMinimumHeight(36)
        close.clicked.connect(self.accept)
        footer.addStretch()
        footer.addWidget(refresh)
        footer.addWidget(close)
        layout.addLayout(footer)
        self.refresh()

    def refresh(self) -> None:
        selected_process = self.process_list.currentItem().data(Qt.ItemDataRole.UserRole) if self.process_list.currentItem() else None
        selected_automation = self.automation_list.currentItem().data(Qt.ItemDataRole.UserRole) if self.automation_list.currentItem() else None
        self.process_list.clear()
        for item in self.service.process_manager.list_processes(200):
            progress = item.get("progress", [])
            detail = progress[-1].get("message", "") if progress else item.get("error") or item.get("result", "")
            status_names = {"pending": "En cola", "running": "En curso", "paused": "En pausa", "completed": "Completado", "failed": "Fallido", "cancelled": "Cancelado"}
            row = QListWidgetItem(f"{item['label']}\n{status_names.get(item['status'], item['status'])} · {str(detail)[:220]}")
            row.setData(Qt.ItemDataRole.UserRole, item["id"])
            row.setToolTip(str(item.get("error") or item.get("result") or detail))
            row.setSizeHint(QSize(520, 72))
            self.process_list.addItem(row)
            if item["id"] == selected_process:
                self.process_list.setCurrentItem(row)
        self.automation_list.clear()
        for item in self.service.process_manager.list_automations(300):
            schedule = item["schedule"]
            recurrence = f"Cada {schedule.get('interval_minutes')} min" if schedule.get("kind") == "interval" else f"Diaria · {schedule.get('at_time', 'hora no definida')}"
            if schedule.get("kind") == "weekly":
                weekday_names = ("Lun", "Mar", "Mié", "Jue", "Vie", "Sáb", "Dom")
                recurrence = f"Semanal · {schedule.get('at_time', '—')} · " + ", ".join(weekday_names[day] for day in schedule.get("weekdays", []) if 0 <= day <= 6)
            state = "Activa" if item["enabled"] else "En pausa"
            next_run = str(item.get("next_run_at") or "—")
            try:
                next_run = datetime.fromisoformat(next_run).astimezone().strftime("%d/%m/%Y %H:%M")
            except ValueError:
                pass
            last_result = str(item.get("last_result") or "Sin ejecuciones todavía").replace("\n", " ")
            row = QListWidgetItem(f"{item['name']}\n{state} · {recurrence}\nPróxima: {next_run}\nÚltimo resultado: {last_result[:150]}")
            row.setData(Qt.ItemDataRole.UserRole, item["id"])
            row.setToolTip(str(item.get("last_result") or "Sin ejecuciones todavía"))
            row.setSizeHint(QSize(520, 96))
            self.automation_list.addItem(row)
            if item["id"] == selected_automation:
                self.automation_list.setCurrentItem(row)
        self._update_action_states()

    def _update_action_states(self, *_args) -> None:
        process_id = self._selected_id(self.process_list) if hasattr(self, "process_list") else None
        try:
            process = self.service.process_manager.get_process(process_id) if process_id else None
        except (KeyError, ValueError):
            process = None
        status = process.get("status") if process else None
        if hasattr(self, "process_action_buttons"):
            for button, enabled in zip(self.process_action_buttons, (
                status in {"pending", "running"}, status in {"paused", "failed"}, status in {"pending", "running", "paused"},
            )):
                button.setEnabled(bool(enabled) and self.tabs.currentIndex() == 0)
        automation_id = self._selected_id(self.automation_list) if hasattr(self, "automation_list") else None
        try:
            automation = self.service.process_manager.get_automation(automation_id) if automation_id else None
        except (KeyError, ValueError):
            # During refresh, Qt emits selection-changed while the deleted row is being removed.
            automation = None
        if hasattr(self, "automation_toggle"):
            self.automation_toggle.setText("Pausar" if automation and automation["enabled"] else "Reanudar")
            enabled = bool(automation) and self.tabs.currentIndex() == 1
            self.automation_toggle.setEnabled(enabled)
            self.automation_history.setEnabled(enabled)
            self.automation_delete.setEnabled(enabled)

    def _selected_id(self, widget: QListWidget) -> str | None:
        item = widget.currentItem()
        return item.data(Qt.ItemDataRole.UserRole) if item else None

    def _control_process(self, action: str) -> None:
        process_id = self._selected_id(self.process_list)
        if not process_id:
            QMessageBox.information(self, "Selecciona un proceso", "Elige un proceso de la lista primero.")
            return
        try:
            getattr(self.service.process_manager, f"{action}_process")(process_id)
        except ValueError as exc:
            QMessageBox.information(self, "Proceso", str(exc))
        self.refresh()

    def _toggle_automation(self) -> None:
        automation_id = self._selected_id(self.automation_list)
        if not automation_id:
            QMessageBox.information(self, "Selecciona una automatización", "Elige una automatización de la lista primero.")
            return
        automation = self.service.process_manager.get_automation(automation_id)
        self.service.process_manager.set_automation_enabled(automation_id, not automation["enabled"])
        self.refresh()

    def _delete_automation(self) -> None:
        automation_id = self._selected_id(self.automation_list)
        if not automation_id:
            QMessageBox.information(self, "Selecciona una automatización", "Elige una automatización de la lista primero.")
            return
        try:
            answer = QMessageBox.question(
                self, "Eliminar automatización",
                "¿Eliminar esta automatización? El chat y el historial de ejecuciones se conservan.",
            )
            if answer == QMessageBox.StandardButton.Yes:
                self.automation_delete.setEnabled(False)
                self.service.process_manager.delete_automation(automation_id)
                self.refresh()
        except Exception as exc:  # keep exceptions from Qt button slots from terminating the app
            QMessageBox.warning(self, "No se pudo eliminar", str(exc))
            try:
                self.refresh()
            except Exception:
                pass

    def _show_automation_history(self) -> None:
        automation_id = self._selected_id(self.automation_list)
        if not automation_id:
            QMessageBox.information(self, "Selecciona una automatización", "Elige una automatización de la lista primero.")
            return
        runs = self.service.process_manager.list_automation_runs(automation_id, 30)
        if not runs:
            text = "Todavía no hay ejecuciones registradas."
        else:
            text = "\n\n".join(
                f"{run['created_at']} · {run['status']}\n{run.get('result') or 'Sin resultado'}"
                for run in runs
            )
        QMessageBox.information(self, "Historial de ejecuciones", text)


class _NotificationBridge(QObject):
    """Queues task completion callbacks from worker threads onto the Qt UI thread."""

    process_completed = pyqtSignal(dict)


class SalacioMainWindow(QMainWindow):
    """Interfaz principal desacoplada de Salacio."""

    _SCROLL_BOTTOM_MARGIN_PX = 30

    def __init__(self, service: SalacioService, *, tray_enabled: bool = False) -> None:
        super().__init__()
        self.service = service
        self._notification_bridge = _NotificationBridge(self)
        self._notification_bridge.process_completed.connect(self._notify_process_finished)
        process_manager = getattr(self.service, "process_manager", None)
        if process_manager is not None:
            process_manager.completion_callback = self._notification_bridge.process_completed.emit
        self._pending_notification_conversation: str | None = None
        self._tray_enabled = bool(tray_enabled and QSystemTrayIcon.isSystemTrayAvailable())
        self._close_to_tray = bool(getattr(service.settings.ui, "close_to_tray", False))
        self._quit_requested = False
        self.tray_icon: QSystemTrayIcon | None = None
        self.assistant_name = self.service.settings.app.name
        self.current_conv_id: str | None = None
        self._open_conversation_ids: list[str] = []
        self._shortcuts: dict[str, str] = {}
        self._chat_pages: dict[str, ConversationChatPage] = {}
        self._active_chat_page: ConversationChatPage | None = None
        self._chat_widget_page_ids: dict[QObject, str] = {}
        self.worker: AgentWorker | None = None
        self.model_switch_worker: ModelSwitchWorker | None = None
        self._streaming_buffer = ""
        self._stream_ui_buffer: StreamingBuffer | None = None
        self._pending_user_message: str | None = None
        self._pending_standard_report_command: str | None = None
        self._pending_attachments: list[dict[str, Any]] = []
        self._sidebar_mode = "conversations"
        self._active_project_id: str | None = None
        self._collapsed_project_ids: set[str] = set()
        self._voice_worker: TranscriptionWorker | None = None
        self._voice_recording_path: str | None = None
        self._voice_capture: QMediaCaptureSession | None = None
        self._voice_audio_input: QAudioInput | None = None
        self._voice_recorder: QMediaRecorder | None = None
        self._speech_worker: SpeechSynthesisWorker | None = None
        self._speech_cancel_requested = False
        self._speech_playback_path: str | None = None
        self._speech_output = QMediaPlayer(self)
        self._speech_audio_output = QAudioOutput(self)
        self._speech_output.setAudioOutput(self._speech_audio_output)
        self._speech_output.playbackStateChanged.connect(self._on_speech_playback_state)
        self._speech_output.errorOccurred.connect(self._on_speech_playback_error)
        self._programmatic_scroll = False
        self._generation_active = False
        self._panel_animations: dict[QWidget, QVariantAnimation] = {}
        self._scroll_animation: QPropertyAnimation | None = None
        self._follow_bottom = True
        self._scroll_sync_pending = False
        self._scroll_anchor_value = 0
        self._scroll_user_generation = 0
        self._scroll_user_generation_at_sync = 0
        self._manual_scroll_pending = False
        self._status_animation: QPropertyAnimation | None = None
        self._status_color = "#22c55e"
        self._saved_splitter_sizes: list[int] = [230, 680, 300]
        self._splitter_syncing = False
        self._ui_settings = QSettings("Salacio", "SalacioDesktop")

        ui_cfg = self.service.settings.ui
        self.setWindowTitle(
            f"{self.assistant_name} — {self.service.settings.app.full_name}"
        )
        self.setWindowIcon(application_icon())
        self.setMinimumSize(700, 480)
        self.resize(ui_cfg.window_width, ui_cfg.window_height)
        self.setStyleSheet(CRIMSON_DARK_STYLESHEET)

        self._build_ui()
        self._stream_ui_buffer = StreamingBuffer(self._on_stream_flush, parent=self)
        self._setup_shortcuts()
        self._restore_ui_state()
        # A fresh draft is a UI-only page; SQLite is touched after the first send.
        self._load_conversations()
        self._show_draft_conversation()
        self._refresh_model_badge()
        self._refresh_resources()

        app_inst = QApplication.instance()
        if app_inst is not None:
            app_inst.installEventFilter(self)

        self.resource_timer = QTimer(self)
        self.resource_timer.timeout.connect(self._refresh_resources)
        self.resource_timer.start(ui_cfg.resource_poll_interval_ms)
        self._setup_system_tray()

    def _build_ui(self) -> None:
        central = QWidget()
        root_layout = QVBoxLayout(central)
        root_layout.setContentsMargins(10, 10, 10, 10)
        root_layout.setSpacing(8)

        # Barra superior: paneles plegables, estado, modelo, recursos
        header = QWidget()
        header.setObjectName("HeaderBar")
        h_layout = QHBoxLayout(header)
        h_layout.setContentsMargins(12, 8, 12, 8)
        h_layout.setSpacing(8)
        h_layout.setAlignment(Qt.AlignmentFlag.AlignVCenter)

        self.toggle_left_btn = QPushButton()
        self.toggle_left_btn.setIcon(svg_icon("menu"))
        self.toggle_left_btn.setObjectName("TogglePanelBtn")
        self.toggle_left_btn.setFixedSize(36, 36)
        self.toggle_left_btn.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.toggle_left_btn.setCheckable(True)
        self.toggle_left_btn.setChecked(True)
        self.toggle_left_btn.setToolTip("Contraer historial")
        self.toggle_left_btn.clicked.connect(self._toggle_left_panel)

        self.status_dot = QLabel("●")
        self.status_dot.setStyleSheet("color: #22c55e; font-size: 14px;")
        self.status_label = QLabel("Listo")
        self.status_label.setStyleSheet("font-weight: 600;")

        self.model_badge = QLabel("Modelo: cargando...")
        self.model_badge.setObjectName("ModelBadge")

        self.resource_badge = QLabel("CPU --% | RAM -- | GPU --")
        self.resource_badge.setObjectName("ResourceBadge")

        self.clock_label = QLabel()
        self.clock_label.setObjectName("ClockBadge")
        self._clock_timer = QTimer(self)
        self._clock_timer.timeout.connect(self._refresh_clock)
        self._clock_timer.start(1000)
        self._refresh_clock()

        h_layout.addWidget(self.toggle_left_btn)
        h_layout.addWidget(self.status_dot)
        h_layout.addWidget(self.status_label)
        h_layout.addStretch()
        h_layout.addWidget(self.model_badge)
        h_layout.addWidget(self._make_header_divider(header))
        h_layout.addWidget(self.resource_badge)
        h_layout.addWidget(self._make_header_divider(header))
        h_layout.addWidget(self.clock_label)
        self.toggle_activity_btn = QPushButton()
        self.toggle_activity_btn.setObjectName("ActivityToggleBtn")
        self.toggle_activity_btn.setIcon(svg_icon("activity"))
        self.toggle_activity_btn.setFixedSize(34, 34)
        self.toggle_activity_btn.setIconSize(QSize(17, 17))
        self.toggle_activity_btn.setCheckable(True)
        self.toggle_activity_btn.setChecked(True)
        self.toggle_activity_btn.setToolTip("Ocultar actividad y herramientas")
        self.toggle_activity_btn.setAccessibleName("Mostrar u ocultar actividad y herramientas")
        self.toggle_activity_btn.toggled.connect(self._toggle_right_panel)
        h_layout.addWidget(self.toggle_activity_btn)
        root_layout.addWidget(header)

        # Cuerpo principal en 3 columnas: Historial | Chat | Acciones
        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        self.splitter.splitterMoved.connect(self._on_splitter_moved)
        self.splitter.setChildrenCollapsible(True)

        # Panel izquierdo: Conversaciones
        self.left_panel = QWidget()
        self.left_panel.setObjectName("Sidebar")
        self.left_panel.setMinimumWidth(0)
        self.left_panel.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
        left_layout = QVBoxLayout(self.left_panel)
        left_layout.setContentsMargins(8, 8, 8, 8)

        left_heading = QHBoxLayout()
        self.left_title = QLabel("Conversaciones")
        self.left_title.setMinimumWidth(0)
        self.left_title.setStyleSheet("font-weight: 700; font-size: 13px; color: #E7E8EE;")
        self.sidebar_home_btn = QPushButton()
        self.sidebar_home_btn.setIcon(svg_icon("home"))
        self.sidebar_home_btn.setFixedSize(34, 34)
        self.sidebar_home_btn.setToolTip("Ir a Conversaciones")
        self.sidebar_home_btn.setAccessibleName("Conversaciones")
        self.sidebar_home_btn.clicked.connect(self._show_conversations_mode)
        self.projects_btn = QPushButton("Proyectos")
        self.projects_btn.setMinimumHeight(38)
        self.projects_btn.setMinimumWidth(0)
        self.projects_btn.setToolTip("Mostrar los chats organizados por proyecto")
        self.projects_btn.clicked.connect(self._on_projects_button_clicked)
        self.scheduled_btn = QPushButton("Programados")
        self.scheduled_btn.setIcon(svg_icon("activity"))
        self.scheduled_btn.setMinimumHeight(38)
        self.scheduled_btn.setMinimumWidth(0)
        self.scheduled_btn.setToolTip("Mostrar chats programados")
        self.scheduled_btn.setAccessibleName("Programados")
        self.scheduled_btn.clicked.connect(self._show_scheduled_mode)
        self.sidebar_search_btn = QPushButton()
        self.sidebar_search_btn.setIcon(svg_icon("search"))
        self.sidebar_search_btn.setFixedSize(34, 34)
        self.sidebar_search_btn.setToolTip("Buscar en todos los chats")
        self.sidebar_search_btn.setAccessibleName("Buscar conversaciones")
        self.sidebar_search_btn.clicked.connect(self._search_conversations)
        left_heading.addWidget(self.left_title, 1)
        left_heading.addWidget(self.sidebar_home_btn)
        left_heading.addWidget(self.sidebar_search_btn)
        self.new_chat_btn = QPushButton("Nueva conversación")
        self.new_chat_btn.setIcon(svg_icon("plus", "#FFFFFF"))
        self.new_chat_btn.setObjectName("PrimaryBtn")
        self.new_chat_btn.setMinimumWidth(0)
        self.new_chat_btn.clicked.connect(self._create_new_conversation)
        # Backward-compatible handle; the Projects button itself changes to Nuevo proyecto.
        self.new_project_btn = self.projects_btn
        self.conv_list = QListWidget()
        self.conv_list.setObjectName("ConversationList")
        self.conv_list.setMinimumWidth(0)
        self.conv_list.currentItemChanged.connect(self._on_conversation_selected)
        self.conv_list.itemClicked.connect(self._on_sidebar_item_clicked)
        self.conv_list.itemDoubleClicked.connect(self._on_sidebar_item_double_clicked)
        self.conv_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.conv_list.customContextMenuRequested.connect(self._show_conversation_menu)
        self.conv_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.conv_list.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.conv_list.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.sidebar_settings_btn = QPushButton("Configuración")
        self.sidebar_settings_btn.setMinimumWidth(0)
        self.sidebar_settings_btn.setIcon(svg_icon("settings"))
        self.sidebar_settings_btn.setToolTip("Abrir configuración")
        self.sidebar_settings_btn.clicked.connect(self._open_settings)
        self.extensions_btn = QPushButton("Extensiones")
        self.extensions_btn.setIcon(svg_icon("extensions"))
        self.extensions_btn.setMinimumWidth(0)
        self.extensions_btn.setToolTip("Administrar extensiones locales")
        self.extensions_btn.clicked.connect(self._open_extensions)

        left_layout.addLayout(left_heading)
        left_layout.addWidget(self.new_chat_btn)
        left_layout.addWidget(self.projects_btn)
        left_layout.addWidget(self.scheduled_btn)
        self._extension_sidebar_widget = QWidget(self.left_panel)
        self._extension_sidebar_layout = QVBoxLayout(self._extension_sidebar_widget)
        self._extension_sidebar_layout.setContentsMargins(0, 0, 0, 0)
        self._extension_sidebar_layout.setSpacing(6)
        left_layout.addWidget(self._extension_sidebar_widget)
        left_layout.addWidget(self.conv_list, 1)
        left_layout.addWidget(self.extensions_btn)
        left_layout.addWidget(self.sidebar_settings_btn)

        self.left_area = QWidget()
        self.left_area.setObjectName("LeftArea")
        self.left_area.setMinimumWidth(54)
        left_area_layout = QHBoxLayout(self.left_area)
        left_area_layout.setContentsMargins(0, 0, 0, 0)
        left_area_layout.setSpacing(6)
        self.left_rail = QWidget()
        self.left_rail.setObjectName("LeftRail")
        self.left_rail.setFixedWidth(48)
        rail_layout = QVBoxLayout(self.left_rail)
        rail_layout.setContentsMargins(4, 8, 4, 8)
        rail_layout.setSpacing(8)
        self.rail_home_btn = QPushButton()
        self.rail_home_btn.setIcon(svg_icon("home"))
        self.rail_home_btn.setFixedSize(40, 40)
        self.rail_home_btn.setToolTip("Conversaciones")
        self.rail_home_btn.setAccessibleName("Conversaciones")
        self.rail_home_btn.clicked.connect(self._show_conversations_mode)
        self.rail_new_chat_btn = QPushButton()
        self.rail_new_chat_btn.setIcon(svg_icon("plus"))
        self.rail_new_chat_btn.setFixedSize(40, 40)
        self.rail_new_chat_btn.setToolTip("Nueva conversación")
        self.rail_new_chat_btn.clicked.connect(self._create_new_conversation)
        self.rail_search_btn = QPushButton()
        self.rail_search_btn.setIcon(svg_icon("search"))
        self.rail_search_btn.setFixedSize(40, 40)
        self.rail_search_btn.setToolTip("Buscar en todos los chats")
        self.rail_search_btn.setAccessibleName("Buscar conversaciones")
        self.rail_search_btn.clicked.connect(self._search_conversations)
        self.rail_projects_btn = QPushButton()
        self.rail_projects_btn.setIcon(svg_icon("folder"))
        self.rail_projects_btn.setFixedSize(40, 40)
        self.rail_projects_btn.setToolTip("Proyectos")
        self.rail_projects_btn.setAccessibleName("Proyectos")
        self.rail_projects_btn.clicked.connect(self._on_projects_button_clicked)
        self.rail_scheduled_btn = QPushButton()
        self.rail_scheduled_btn.setIcon(svg_icon("activity"))
        self.rail_scheduled_btn.setFixedSize(40, 40)
        self.rail_scheduled_btn.setToolTip("Programados")
        self.rail_scheduled_btn.setAccessibleName("Programados")
        self.rail_scheduled_btn.clicked.connect(self._show_scheduled_mode)
        self.rail_extensions_btn = QPushButton()
        self.rail_extensions_btn.setIcon(svg_icon("extensions"))
        self.rail_extensions_btn.setFixedSize(40, 40)
        self.rail_extensions_btn.setToolTip("Extensiones")
        self.rail_extensions_btn.clicked.connect(self._open_extensions)
        self._extension_rail_widget = QWidget(self.left_rail)
        self._extension_rail_layout = QVBoxLayout(self._extension_rail_widget)
        self._extension_rail_layout.setContentsMargins(0, 0, 0, 0)
        self._extension_rail_layout.setSpacing(6)
        self.rail_settings_btn = QPushButton()
        self.rail_settings_btn.setIcon(svg_icon("settings"))
        self.rail_settings_btn.setFixedSize(40, 40)
        self.rail_settings_btn.setToolTip("Configuración")
        self.rail_settings_btn.clicked.connect(self._open_settings)
        rail_layout.addWidget(self.rail_home_btn)
        rail_layout.addWidget(self.rail_new_chat_btn)
        rail_layout.addWidget(self.rail_search_btn)
        rail_layout.addWidget(self.rail_projects_btn)
        rail_layout.addWidget(self.rail_scheduled_btn)
        rail_layout.addWidget(self._extension_rail_widget)
        rail_layout.addStretch(1)
        rail_layout.addWidget(self.rail_extensions_btn)
        rail_layout.addWidget(self.rail_settings_btn)
        left_area_layout.addWidget(self.left_rail)
        left_area_layout.addWidget(self.left_panel, 1)

        # Panel central: Chat e input
        center_panel = QWidget()
        center_layout = QVBoxLayout(center_panel)
        center_layout.setContentsMargins(4, 0, 4, 0)
        center_layout.setSpacing(8)

        self.chat_stack = QStackedWidget()
        self.chat_stack.setObjectName("ChatStack")

        composer = QFrame(center_panel)
        composer.setObjectName("Composer")
        input_row = QHBoxLayout(composer)
        input_row.setContentsMargins(9, 7, 8, 7)
        input_row.setSpacing(8)
        self.prompt_input = PromptTextEdit()
        self.prompt_input.setObjectName("PromptInput")
        self.prompt_input.setPlaceholderText(
            f"Escribe a {self.assistant_name}… (Enter enviar · Shift+Enter nueva línea)"
        )
        self.prompt_input.setToolTip("Enter envía · Shift+Enter agrega una línea")
        self.prompt_input.setMinimumHeight(38)
        self.prompt_input.setMaximumHeight(108)
        self.prompt_input.setStyleSheet("padding:4px 6px;")
        self.slash_popup = SlashCommandPopup(self)
        self.prompt_input.slash_popup = self.slash_popup
        self.prompt_input.slash_key_handler = self._handle_slash_popup_key
        self._slash_popup_dismissed = False
        self._suppress_slash_suggestions = False
        self.slash_popup.command_chosen.connect(self._complete_slash_command)
        self.prompt_input.textChanged.connect(self._adjust_prompt_height)
        self.prompt_input.textChanged.connect(self._update_slash_suggestions)
        self._context_timer = QTimer(self)
        self._context_timer.setSingleShot(True)
        self._context_timer.timeout.connect(self._update_context_indicator)
        self.prompt_input.textChanged.connect(lambda: self._context_timer.start(180))
        self._adjust_prompt_height()
        self.prompt_input.setAcceptDrops(True)
        self.prompt_input.installEventFilter(self)
        self.prompt_input.submit_requested.connect(self._send_prompt)
        self.prompt_input.image_paste_requested.connect(self._add_clipboard_image)

        self.attachments_row = QWidget()
        self.attachments_row.setObjectName("AttachmentChipsRow")
        self.attachments_layout = QHBoxLayout(self.attachments_row)
        self.attachments_layout.setContentsMargins(2, 0, 2, 0)
        self.attachments_layout.setSpacing(6)
        self.attachments_layout.addStretch(1)
        self.attachments_row.hide()

        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 0, 0, 0)
        btn_row.setSpacing(5)
        self.attach_btn = QPushButton()
        self.attach_btn.setIcon(svg_icon("attach"))
        self.attach_btn.setIconSize(QSize(19, 19))
        self.attach_btn.setObjectName("AttachBtn")
        self.attach_btn.setToolTip("Adjuntar documentos")
        self.attach_btn.setAccessibleName("Adjuntar documentos")
        self.attach_btn.setFixedSize(34, 34)
        self.attach_btn.clicked.connect(self._choose_attachments)
        self.voice_btn = QPushButton()
        self.voice_btn.setIcon(svg_icon("mic"))
        self.voice_btn.setIconSize(QSize(19, 19))
        self.voice_btn.setObjectName("AttachBtn")
        self.voice_btn.setFixedSize(34, 34)
        self.voice_btn.setToolTip("Iniciar dictado por voz")
        self.voice_btn.setAccessibleName(self.voice_btn.toolTip())
        self.voice_btn.clicked.connect(self._toggle_voice_recording)
        voice_settings = getattr(self.service.settings, "voice", None)
        self.voice_btn.setVisible(bool(getattr(voice_settings, "enabled", False)))
        self.send_btn = QPushButton()
        self.send_btn.setIcon(svg_icon("send", "#FFFFFF"))
        self.send_btn.setObjectName("PrimaryBtn")
        self.send_btn.setFixedSize(36, 36)
        self.send_btn.setToolTip("Enviar mensaje")
        self.send_btn.setAccessibleName("Enviar mensaje")
        self.send_btn.clicked.connect(self._send_or_stop)

        self.speech_stop_btn = QPushButton()
        self.speech_stop_btn.setIcon(svg_icon("stop"))
        self.speech_stop_btn.setFixedSize(34, 34)
        self.speech_stop_btn.setToolTip("Detener lectura en voz alta")
        self.speech_stop_btn.setAccessibleName(self.speech_stop_btn.toolTip())
        self.speech_stop_btn.clicked.connect(self._stop_speech)
        self.speech_stop_btn.hide()

        self.stop_btn = QPushButton("Detener")
        self.stop_btn.setIcon(svg_icon("stop"))
        self.stop_btn.setObjectName("StopBtn")
        self.stop_btn.setEnabled(False)
        self.stop_btn.clicked.connect(self._stop_current_task)
        self.stop_btn.hide()

        btn_row.addWidget(self.speech_stop_btn)
        btn_row.addWidget(self.send_btn)
        input_row.addWidget(self.prompt_input)
        input_row.insertWidget(0, self.attach_btn)
        input_row.insertWidget(1, self.voice_btn)
        input_row.addLayout(btn_row)

        center_layout.addWidget(self.chat_stack, stretch=1)
        center_layout.addWidget(self.attachments_row)
        center_layout.addWidget(composer)

        # Panel derecho: Visor de acciones y herramientas
        self.right_panel = QWidget()
        self.right_panel.setObjectName("RightPanel")
        self.right_panel.setMinimumWidth(0)
        self.right_panel.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
        right_layout = QVBoxLayout(self.right_panel)
        right_layout.setContentsMargins(8, 8, 8, 8)

        right_heading = QHBoxLayout()
        right_title = QLabel("Actividad y herramientas")
        right_title.setMinimumWidth(0)
        right_title.setStyleSheet("font-weight: 700; font-size: 13px; color: #E7E8EE;")
        self.process_center_btn = QPushButton("Procesos")
        self.process_center_btn.setFixedHeight(30)
        self.process_center_btn.setToolTip("Ver procesos y automatizaciones programadas")
        self.process_center_btn.clicked.connect(self._show_process_center)
        right_heading.addWidget(right_title, 1)
        right_heading.addWidget(self.process_center_btn)
        self.actions_list = QListWidget()
        self.actions_list.setMinimumWidth(0)
        self.actions_list.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
        self.actions_list.setWordWrap(True)
        self.actions_list.setTextElideMode(Qt.TextElideMode.ElideNone)
        self.actions_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        right_layout.addLayout(right_heading)
        right_layout.addWidget(self.actions_list)

        self.splitter.addWidget(self.left_area)
        self.splitter.addWidget(center_panel)
        self.splitter.addWidget(self.right_panel)
        self.splitter.setSizes(self._saved_splitter_sizes)

        root_layout.addWidget(self.splitter, stretch=1)
        self.setCentralWidget(central)
        extension_ui = getattr(self.service, "extension_ui", None)
        if extension_ui is not None:
            extension_ui.set_change_callback(self._refresh_extension_sidebar)
            extension_ui.set_open_panel_callback(self._open_extension_panel)
            extension_ui.set_open_dialog_callback(self._open_extension_dialog)
            extension_ui.tool_invoker = self._invoke_extension_tool_ui
            self._refresh_extension_sidebar()

    @staticmethod
    def _make_header_divider(parent: QWidget) -> QFrame:
        divider = QFrame(parent)
        divider.setObjectName("HeaderDivider")
        divider.setFrameShape(QFrame.Shape.VLine)
        divider.setFixedHeight(22)
        return divider
        self.prompt_input.setFocus()

    def _refresh_clock(self) -> None:
        now = datetime.now().astimezone()
        weekdays = ("lun", "mar", "mié", "jue", "vie", "sáb", "dom")
        full_weekdays = ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo")
        months = ("ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic")
        full_months = ("enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre")
        date_text = f"{weekdays[now.weekday()]}, {now.day} {months[now.month - 1]} {now.year}"
        full_date = f"{full_weekdays[now.weekday()]}, {now.day} de {full_months[now.month - 1]} de {now.year}"
        self.clock_label.setText(f"{now:%H:%M}  |  {date_text}")
        self.clock_label.setToolTip(f"{full_date} · {now.tzname() or 'hora local'}")

    def _adjust_prompt_height(self) -> None:
        available_width = max(1, self.prompt_input.viewport().width() - 12)
        line_count = 0
        block = self.prompt_input.document().begin()
        while block.isValid():
            text_width = self.prompt_input.fontMetrics().horizontalAdvance(block.text())
            line_count += max(1, math.ceil(text_width / available_width))
            block = block.next()
        target = max(38, min(108, line_count * self.prompt_input.fontMetrics().lineSpacing() + 14))
        if self.prompt_input.height() != target:
            self.prompt_input.setFixedHeight(target)
            if self.slash_popup.isVisible():
                self._position_slash_popup()

    def _update_slash_suggestions(self) -> None:
        if self._suppress_slash_suggestions:
            return
        self._slash_popup_dismissed = False
        text = self.prompt_input.toPlainText()
        first_line = text.splitlines()[0] if text else ""
        if not first_line.startswith("/"):
            self.slash_popup.hide()
            return
        query = first_line.casefold()
        matches = [command for command in self._available_slash_commands() if command["name"].casefold().startswith(query)]
        if not matches or self._slash_popup_dismissed:
            self.slash_popup.hide()
            return
        self.slash_popup.set_commands(matches)
        self._position_slash_popup()
        self.slash_popup.show()
        self.slash_popup.raise_()
        self.prompt_input.setFocus(Qt.FocusReason.OtherFocusReason)

    def _position_slash_popup(self) -> None:
        if not hasattr(self, "slash_popup") or not hasattr(self, "prompt_input"):
            return
        composer = self.prompt_input.parentWidget()
        if composer is None:
            return
        composer_top_left = composer.mapToGlobal(QPoint(0, 0))
        screen = QApplication.screenAt(composer_top_left) or self.screen()
        if screen is None:
            return
        area = screen.availableGeometry().adjusted(10, 10, -10, -10)
        width = min(max(220, composer.width()), 440, area.width())
        self.slash_popup.setFixedWidth(width)
        desired_height = min(4, self.slash_popup.list_widget.count()) * 62 + 12
        above = composer_top_left.y() - area.top() - 6
        if above >= min(62, desired_height):
            height = min(desired_height, above)
            y = composer_top_left.y() - height - 6
        else:
            composer_bottom = composer_top_left.y() + composer.height() + 6
            height = min(desired_height, max(36, area.bottom() - composer_bottom))
            y = min(composer_bottom, area.bottom() - height + 1)
        x = max(area.left(), min(composer_top_left.x(), area.right() - width + 1))
        self.slash_popup.setFixedHeight(height)
        self.slash_popup.move(self.mapFromGlobal(QPoint(x, y)))

    def _handle_slash_popup_key(self, action: str, command: str | None) -> None:
        if action == "dismiss":
            self._slash_popup_dismissed = True
            self.slash_popup.hide()
        elif action == "complete" and command:
            self._complete_slash_command(command)

    def _available_slash_commands(self) -> tuple[dict[str, str], ...]:
        multimodel = bool(getattr(getattr(self.service.settings, "llm", None), "multimodel_enabled", False))
        if multimodel:
            builtins = list(_SLASH_COMMANDS)
        else:
            builtins = [
            command for command in _SLASH_COMMANDS
            if command["name"] not in {"/modo normal", "/modo pro"}
            ]
        ui_registry = getattr(self.service, "extension_ui", None)
        if ui_registry is not None:
            builtins.extend(
                {"name": contribution.name, "description": contribution.description, "icon": "extensions"}
                for contribution in ui_registry.commands.values()
            )
        return tuple(builtins)

    def _complete_slash_command(self, command: str) -> None:
        if not any(item["name"] == command for item in self._available_slash_commands()):
            return
        self._suppress_slash_suggestions = True
        self.prompt_input.setPlainText(command + " ")
        self.prompt_input.moveCursor(QTextCursor.MoveOperation.End)
        self._suppress_slash_suggestions = False
        self.slash_popup.hide()
        self.prompt_input.setFocus()

    def _ensure_chat_page(self, conv_id: str) -> ConversationChatPage:
        page = self._chat_pages.get(conv_id)
        if page is not None:
            return page
        page = ConversationChatPage(conv_id, self.chat_stack)
        page.continuation_requested.connect(self._continue_in_new_chat)
        self._chat_pages[conv_id] = page
        page.layout_ready.connect(lambda cid=conv_id: self._on_chat_page_layout_ready(cid))
        self.chat_stack.addWidget(page)
        page.setAcceptDrops(True)
        page.installEventFilter(self)
        page.scroll_area.installEventFilter(self)
        page.scroll_area.viewport().installEventFilter(self)
        page.content.installEventFilter(self)
        page.scroll_area.setAcceptDrops(True)
        page.scroll_area.viewport().setAcceptDrops(True)
        page.content.setAcceptDrops(True)
        bar = page.scroll_area.verticalScrollBar()
        bar.installEventFilter(self)
        bar.valueChanged.connect(
            lambda value, cid=conv_id: self._on_chat_scrolled(value, cid)
        )
        page.scroll_button.clicked.connect(
            lambda _checked=False, cid=conv_id: self._jump_to_bottom(cid)
        )
        scroll_value_key = f"scroll/{conv_id}/value"
        has_saved_scroll = self._ui_settings.contains(scroll_value_key)
        saved_value = self._ui_settings.value(scroll_value_key, 0, type=int)
        saved_follow = self._ui_settings.value(f"scroll/{conv_id}/follow", type=bool)
        if has_saved_scroll:
            page.scroll_anchor_value = max(0, int(saved_value))
            page.follow_bottom = bool(saved_follow) if saved_follow is not None else False
            page.has_saved_scroll = True
        else:
            page.has_saved_scroll = False
        return page

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._update_message_widths()
        QTimer.singleShot(0, self._update_message_widths)
        self._adjust_prompt_height()
        compact = self.width() < 850
        self.model_badge.setVisible(not compact)
        self.resource_badge.setVisible(self.width() >= 1020)
        self.clock_label.setVisible(True)
        if self.slash_popup.isVisible():
            self._position_slash_popup()

    def _update_message_widths(self) -> None:
        for page in self._chat_pages.values():
            available = max(1, page.scroll_area.viewport().width() - 16)
            for card in page.message_widgets.values():
                if card.property("messageRole") == "user":
                    self._fit_user_message_width(card, available)
                else:
                    card.setMaximumWidth(16777215)
            if page.pending_card is not None:
                self._fit_user_message_width(page.pending_card, available)

    @staticmethod
    def _fit_user_message_width(card: MessageCard, available: int) -> int:
        maximum = max(1, int(available * 0.50))
        lines = card.raw_text.replace("\r\n", "\n").replace("\r", "\n").split("\n") or [""]
        text_width = max((card.fontMetrics().horizontalAdvance(line) for line in lines), default=0) + 40
        actions_width = sum(
            card.actions_layout.itemAt(index).widget().sizeHint().width()
            for index in range(card.actions_layout.count())
            if card.actions_layout.itemAt(index).widget() is not None
        ) + 32
        width = min(maximum, max(180, text_width, actions_width))
        card.setMinimumWidth(width)
        card.setMaximumWidth(width)
        return width

    def _on_chat_page_layout_ready(self, conversation_id: str) -> None:
        page = self._chat_pages.get(conversation_id)
        if page is not None and page.scroll_sync_deferred and page.isVisible():
            page.scroll_sync_deferred = False
            self._schedule_scroll_sync(page.scroll_anchor_value, page)

    def _store_active_page_state(self) -> None:
        page = self._active_chat_page
        if page is None:
            return
        page.message_widgets = self._message_widgets
        page.rendered_ids = self._rendered_message_ids
        page.streaming_card = self._streaming_card
        page.follow_bottom = self._follow_bottom
        page.programmatic_scroll = self._programmatic_scroll
        page.scroll_user_generation = self._scroll_user_generation
        page.manual_scroll_pending = self._manual_scroll_pending
        page.scroll_sync_pending = self._scroll_sync_pending
        page.scroll_anchor_value = self._scroll_anchor_value
        page.scroll_user_generation_at_sync = self._scroll_user_generation_at_sync
        page.scroll_animation = self._scroll_animation
        bar = page.scroll_area.verticalScrollBar()
        page.scroll_anchor_value = bar.value()
        self._ui_settings.setValue(f"scroll/{page.conversation_id}/value", bar.value())
        self._ui_settings.setValue(f"scroll/{page.conversation_id}/follow", page.follow_bottom)

    def _activate_chat_page(self, conv_id: str) -> ConversationChatPage:
        page = self._ensure_chat_page(conv_id)
        if self._active_chat_page is page:
            return page
        self._store_active_page_state()
        self._active_chat_page = page
        self.chat_view = page.scroll_area
        self.chat_content = page.content
        self.chat_layout = page.layout
        self.scroll_bottom_btn = page.scroll_button
        self._message_widgets = page.message_widgets
        self._rendered_message_ids = page.rendered_ids
        self._streaming_card = page.streaming_card
        self._follow_bottom = page.follow_bottom
        self._programmatic_scroll = page.programmatic_scroll
        self._scroll_user_generation = page.scroll_user_generation
        self._manual_scroll_pending = page.manual_scroll_pending
        self._scroll_sync_pending = page.scroll_sync_pending
        self._scroll_anchor_value = page.scroll_anchor_value
        self._scroll_user_generation_at_sync = page.scroll_user_generation_at_sync
        self._scroll_animation = page.scroll_animation
        self.chat_stack.setCurrentWidget(page)
        self._refresh_activity_events(conv_id)
        self._position_scroll_button(page)
        self._update_scroll_button(page)
        return page

    def _setup_shortcuts(self) -> None:
        self._shortcut_objects: list[QShortcut] = []
        self._install_shortcuts()

    def _install_shortcuts(self) -> None:
        self._shortcuts = shortcuts_for(getattr(self.service.settings.ui, "keyboard_shortcuts", {}))
        self.prompt_input.send_key_sequence = QKeySequence(self._shortcuts["send"])
        actions = {
            "new_chat": self._create_new_conversation,
            "next_chat": lambda: self._cycle_open_conversation(1),
            "previous_chat": lambda: self._cycle_open_conversation(-1),
            "toggle_history": lambda: self._toggle_left_panel(not self.left_panel.isVisible()),
            "toggle_activity": lambda: self._toggle_right_panel(not self.right_panel.isVisible()),
            "search": self._search_conversations,
            "focus_composer": self.prompt_input.setFocus,
            "close_chat": self._close_current_session_chat,
            "send": self._send_prompt,
            "copy_last": self._copy_last_answer,
            "settings": self._open_settings,
        }
        self._shortcut_actions = actions
        if hasattr(self, "_esc_shortcut"):
            self._esc_shortcut.setKey(QKeySequence("Escape"))
        else:
            self._esc_shortcut = QShortcut(QKeySequence("Escape"), self)
            self._esc_shortcut.activated.connect(self._on_escape_pressed)
        if self._active_chat_page is not None:
            self._update_welcome_shortcuts(self._active_chat_page)
        self.prompt_input.setToolTip(f"{self._shortcuts['send']} envía · Shift+Enter agrega una línea · {self._shortcuts['focus_composer']} enfoca el campo")
        self.send_btn.setToolTip(f"Enviar mensaje · {self._shortcuts['send']}")
        self.toggle_left_btn.setToolTip(f"Mostrar u ocultar historial · {self._shortcuts['toggle_history']}")
        self.toggle_activity_btn.setToolTip(f"Mostrar u ocultar actividad · {self._shortcuts['toggle_activity']}")
        self.new_chat_btn.setToolTip(f"Nueva conversación · {self._shortcuts['new_chat']}")
        self.rail_new_chat_btn.setToolTip(f"Nueva conversación · {self._shortcuts['new_chat']}")
        self.sidebar_settings_btn.setToolTip(f"Abrir configuración · {self._shortcuts['settings']}")
        self.rail_settings_btn.setToolTip(f"Abrir configuración · {self._shortcuts['settings']}")

    def _search_conversations(self) -> None:
        memory = getattr(self.service, "memory", None)
        if memory is None or not hasattr(memory, "list_conversations"):
            return
        conversations = []
        summaries = memory.list_conversations(limit=100_000)
        for summary in summaries:
            messages = self.service.get_messages(summary.id)
            matching_text = "\n".join(
                str(message.get("content", ""))
                for message in messages
                if message.get("role") in {"user", "assistant"}
            )
            conversations.append((summary.id, summary.title, matching_text, summary.updated_at))
        conversations.sort(key=lambda item: item[3] or "", reverse=True)
        dialog = ConversationSearchDialog(
            [(conv_id, title, content) for conv_id, title, content, _updated in conversations], self
        )
        if dialog.exec() == QDialog.DialogCode.Accepted:
            selected = dialog.selected_conversation_id()
            if selected:
                self._select_conversation(selected)

    def _cycle_open_conversation(self, direction: int) -> None:
        if self.worker is not None or self.model_switch_worker is not None:
            return
        ids = [cid for cid in self._open_conversation_ids if any(c.id == cid for c in self.service.list_conversations())]
        if len(ids) < 2 or self.current_conv_id not in ids:
            return
        self._open_conversation_ids = ids
        target = ids[(ids.index(self.current_conv_id) + direction) % len(ids)]
        self._select_conversation(target)

    def _select_conversation(self, conv_id: str) -> None:
        for index in range(self.conv_list.count()):
            item = self.conv_list.item(index)
            if item.data(Qt.ItemDataRole.UserRole) == conv_id:
                self.conv_list.setCurrentItem(item)
                return

    def _close_current_session_chat(self) -> None:
        if not self.current_conv_id or self.worker is not None or self.model_switch_worker is not None:
            return
        closing = self.current_conv_id
        self._open_conversation_ids = [cid for cid in self._open_conversation_ids if cid != closing]
        if self._open_conversation_ids:
            self._select_conversation(self._open_conversation_ids[-1])
        else:
            self.conv_list.setCurrentRow(-1)
            self._show_draft_conversation()

    def _copy_last_answer(self) -> None:
        if not self.current_conv_id:
            return
        last = next((m for m in reversed(self.service.get_messages(self.current_conv_id)) if m.get("role") == "assistant"), None)
        if last:
            QApplication.clipboard().setText(last.get("content", ""))

    def _on_escape_pressed(self) -> None:
        if self.slash_popup.isVisible():
            self._handle_slash_popup_key("dismiss", None)
            return
        if self.worker is not None:
            self._stop_current_task()

    def _page_for_widget(self, widget: QObject) -> ConversationChatPage | None:
        conversation_id = self._chat_widget_page_ids.get(widget)
        if conversation_id is not None:
            return self._chat_pages.get(conversation_id)
        for page in self._chat_pages.values():
            if widget in (page, page.content, page.scroll_area, page.scroll_area.viewport(), page.scroll_area.verticalScrollBar()):
                return page
        return None

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802
        page = self._page_for_widget(watched)
        is_drop_target = watched is self.prompt_input or page is not None
        if is_drop_target and event.type() == QEvent.Type.DragEnter and isinstance(event, QDragEnterEvent):
            if event.mimeData().hasUrls():
                event.acceptProposedAction()
                return True
        if is_drop_target and event.type() == QEvent.Type.Drop and isinstance(event, QDropEvent):
            if event.mimeData().hasUrls():
                self._add_attachment_paths(
                    [url.toLocalFile() for url in event.mimeData().urls() if url.isLocalFile()]
                )
                event.acceptProposedAction()
                return True
        if page is not None and watched is page.scroll_area and event.type() == QEvent.Type.Resize:
            self._position_scroll_button(page)
            return False

        scroll_targets = page is not None and watched in (
            page.scroll_area.viewport(), page.scroll_area.verticalScrollBar()
        )
        scroll_text = isinstance(watched, RichTextBlock)
        scrollbar = page is not None and watched is page.scroll_area.verticalScrollBar()
        key_scroll = (
            event.type() == QEvent.Type.KeyPress
            and isinstance(event, QKeyEvent)
            and event.key() in (
                Qt.Key.Key_Up,
                Qt.Key.Key_Down,
                Qt.Key.Key_Home,
                Qt.Key.Key_End,
                Qt.Key.Key_PageUp,
                Qt.Key.Key_PageDown,
            )
        )
        mouse_scrollbar = scrollbar and (
            event.type() == QEvent.Type.MouseButtonPress
            or (event.type() == QEvent.Type.MouseMove and bool(event.buttons()))
        )
        if (scroll_targets or scroll_text) and (
            event.type() == QEvent.Type.Wheel or key_scroll or mouse_scrollbar
        ) and page is not None:
            page.manual_scroll_pending = True
            page.scroll_user_generation += 1
            if page.scroll_animation is not None:
                page.scroll_animation.stop()
                page.scroll_animation.deleteLater()
                page.scroll_animation = None
            if page is self._active_chat_page:
                self._manual_scroll_pending = True
                self._scroll_user_generation = page.scroll_user_generation
                self._scroll_animation = None

            def finish_manual_scroll() -> None:
                bar = page.scroll_area.verticalScrollBar()
                page.follow_bottom = bar.maximum() - bar.value() <= self._SCROLL_BOTTOM_MARGIN_PX
                page.manual_scroll_pending = False
                if page is self._active_chat_page:
                    self._follow_bottom = page.follow_bottom
                    self._manual_scroll_pending = False
                    self._update_scroll_button(page)

            QTimer.singleShot(0, finish_manual_scroll)

        if event.type() == QEvent.Type.KeyPress and isinstance(event, QKeyEvent):
            if not self.isActiveWindow():
                return False
            if (
                QApplication.activeModalWidget() is not None
                or QApplication.activePopupWidget() is not None
            ):
                return False

            focus = QApplication.focusWidget()
            mods = event.modifiers()
            is_text_focus = focus is self.prompt_input or isinstance(focus, (QLineEdit, QTextEdit, QPlainTextEdit)) and not focus.isReadOnly()
            for key, callback in getattr(self, "_shortcut_actions", {}).items():
                configured = self._shortcuts.get(key, "")
                if key == "send" or not _key_event_matches(event, configured):
                    continue
                if key in {"toggle_history", "toggle_activity"} and self._panel_animations:
                    return True
                normalized = QKeySequence(configured).toString().casefold().replace("control", "ctrl")
                standard_editing = normalized in {"ctrl+c", "ctrl+v", "ctrl+x", "ctrl+a", "ctrl+z", "ctrl+y", "ctrl+shift+z"}
                if is_text_focus and standard_editing:
                    continue
                callback()
                return True
            if focus is self.prompt_input or isinstance(
                focus,
                (QAbstractSpinBox, QComboBox),
            ):
                return False
            if isinstance(focus, (QLineEdit, QTextEdit, QPlainTextEdit)) and not focus.isReadOnly():
                return False
            if isinstance(focus, QListWidget) and event.key() in (
                Qt.Key.Key_Up,
                Qt.Key.Key_Down,
                Qt.Key.Key_Home,
                Qt.Key.Key_End,
                Qt.Key.Key_PageUp,
                Qt.Key.Key_PageDown,
                Qt.Key.Key_Return,
                Qt.Key.Key_Enter,
                Qt.Key.Key_Delete,
            ):
                return False

            mods = event.modifiers()
            if mods & (
                Qt.KeyboardModifier.ControlModifier
                | Qt.KeyboardModifier.AltModifier
                | Qt.KeyboardModifier.MetaModifier
            ):
                return False

            text = event.text()
            if text and text.isprintable() and event.key() not in (
                Qt.Key.Key_Escape,
                Qt.Key.Key_Tab,
                Qt.Key.Key_Backtab,
                Qt.Key.Key_Return,
                Qt.Key.Key_Enter,
            ):
                self.prompt_input.setFocus()
                self.prompt_input.insertPlainText(text)
                return True

        return super().eventFilter(watched, event)

    def _position_scroll_button(self, page: ConversationChatPage | None = None) -> None:
        page = page or self._active_chat_page
        if page is None:
            return
        btn = page.scroll_button
        btn.adjustSize()
        vp = page.scroll_area.viewport()
        if vp is not None:
            x = max(12, vp.width() - btn.width() - 16)
            y = max(12, vp.height() - btn.height() - 14)
            btn.move(x, y)
            page.context_line.setGeometry(0, max(0, vp.height() - 2), vp.width(), 2)
            page.continue_button.adjustSize()
            bar = page.scroll_area.verticalScrollBar()
            scroll_visible = not page.follow_bottom and bar.maximum() - bar.value() > self._SCROLL_BOTTOM_MARGIN_PX
            continue_x = max(12, vp.width() - page.continue_button.width() - 16 - (btn.width() + 8 if scroll_visible else 0))
            page.continue_button.move(continue_x, y)

    def _on_chat_scrolled(self, value: int, conversation_id: str) -> None:
        page = self._chat_pages.get(conversation_id)
        if page is None or page.programmatic_scroll or (
            page.scroll_animation is not None
            and page.scroll_animation.state() == QAbstractAnimation.State.Running
        ):
            return
        if page.manual_scroll_pending:
            bar = page.scroll_area.verticalScrollBar()
            page.follow_bottom = bar.maximum() - value <= self._SCROLL_BOTTOM_MARGIN_PX
        self._ui_settings.setValue(f"scroll/{conversation_id}/value", value)
        self._ui_settings.setValue(f"scroll/{conversation_id}/follow", page.follow_bottom)
        if page is self._active_chat_page:
            self._follow_bottom = page.follow_bottom
            self._update_scroll_button(page)

    def _jump_to_bottom(self, conversation_id: str | None = None) -> None:
        page = self._chat_pages.get(conversation_id or self.current_conv_id or "")
        if page is None:
            return
        page.follow_bottom = True
        if page is self._active_chat_page:
            self._follow_bottom = True
        sb = page.scroll_area.verticalScrollBar()
        if sb is None:
            return
        if page.scroll_animation is not None:
            page.scroll_animation.stop()
            page.scroll_animation.deleteLater()
        animation = QPropertyAnimation(sb, b"value", self)
        animation.setDuration(200)
        animation.setEasingCurve(QEasingCurve.Type.OutCubic)
        animation.setStartValue(sb.value())
        animation.setEndValue(sb.maximum())

        def finish() -> None:
            if page.scroll_animation is animation:
                page.scroll_animation = None
            if page is self._active_chat_page and self._scroll_animation is animation:
                self._scroll_animation = None
            animation.deleteLater()
            self._update_scroll_button(page)

        animation.finished.connect(finish)
        page.scroll_animation = animation
        if page is self._active_chat_page:
            self._scroll_animation = animation
        animation.start()
        self.prompt_input.setFocus()

    def _on_splitter_moved(self, _pos: int, _index: int) -> None:
        if self._splitter_syncing:
            return
        sizes = self.splitter.sizes()
        if len(sizes) != 3:
            return
        # QSplitter reports handles zero-based in this desktop layout.
        if _index == 0:
            if self.left_area in self._panel_animations:
                return
            if self.left_panel.isVisible() and sizes[0] <= 110:
                self._saved_splitter_sizes[0] = max(230, sizes[0])
                self._set_left_panel_mode(False, 54)
                return
            if not self.left_panel.isVisible() and sizes[0] > 110:
                self._saved_splitter_sizes[0] = sizes[0]
                self._set_left_panel_mode(True, sizes[0])
                return
            if self.left_panel.isVisible() and sizes[0] > 54:
                self._saved_splitter_sizes[0] = sizes[0]
        elif _index == 1 and self.right_panel.isVisible() and sizes[2] <= 80:
            if sizes[2] > 0:
                self._saved_splitter_sizes[2] = max(180, sizes[2])
            self.right_panel.hide()
            self._set_activity_toggle(False)
            sizes[2] = 0
            self._set_splitter_sizes(sizes)
            return
        if sizes[1] > 0:
            self._saved_splitter_sizes[1] = sizes[1]
        if self.right_panel.isVisible() and sizes[2] > 0:
            self._saved_splitter_sizes[2] = sizes[2]

    def _set_splitter_sizes(self, sizes: list[int]) -> None:
        self._splitter_syncing = True
        try:
            self.splitter.setSizes(sizes)
        finally:
            self._splitter_syncing = False
        self._update_message_widths()

    def _set_left_panel_mode(self, expanded: bool, width: int | None = None) -> None:
        self.left_area.show()
        self.left_panel.setVisible(expanded)
        self.left_rail.setVisible(not expanded)
        self.toggle_left_btn.setChecked(expanded)
        self.toggle_left_btn.setToolTip(
            f"{'Contraer' if expanded else 'Expandir'} historial · {getattr(self, '_shortcuts', {}).get('toggle_history', 'Ctrl+B')} · Actividad {getattr(self, '_shortcuts', {}).get('toggle_activity', 'Ctrl+Shift+A')}"
        )
        sizes = self.splitter.sizes()
        if len(sizes) == 3:
            sizes[0] = width if width is not None else (self._saved_splitter_sizes[0] if expanded else 54)
            self._set_splitter_sizes(sizes)

    def _apply_panel_visibility(self, left_visible: bool, right_visible: bool) -> None:
        self.left_area.setVisible(True)
        self.left_panel.setVisible(left_visible)
        self.left_rail.setVisible(not left_visible)
        self.right_panel.setVisible(right_visible)
        self._set_activity_toggle(right_visible)
        self.toggle_left_btn.setChecked(left_visible)
        self.toggle_left_btn.setToolTip(
            f"{'Contraer' if left_visible else 'Expandir'} historial · {getattr(self, '_shortcuts', {}).get('toggle_history', 'Ctrl+B')} · Actividad {getattr(self, '_shortcuts', {}).get('toggle_activity', 'Ctrl+Shift+A')}"
        )
        sizes = [
            self._saved_splitter_sizes[0] if left_visible else 54,
            max(self._saved_splitter_sizes[1], 320),
            self._saved_splitter_sizes[2] if right_visible else 0,
        ]
        self._set_splitter_sizes(sizes)

    def _animate_panel(self, panel: QWidget, visible: bool, size_index: int) -> None:
        is_left = panel is self.left_panel
        sizes = self.splitter.sizes()
        if len(sizes) != 3:
            return
        previous = self._panel_animations.pop(panel, None)
        if previous is not None:
            previous.stop()
            previous.deleteLater()
        start_sizes = list(sizes)
        current_width = start_sizes[size_index]
        collapsed_width = 54 if is_left else 0
        if visible:
            target = max(54 if is_left else 80, self._saved_splitter_sizes[size_index])
            if is_left:
                self.left_area.show()
                self.left_rail.hide()
            panel.show()
        else:
            if panel.isVisible() and current_width > collapsed_width:
                self._saved_splitter_sizes[size_index] = current_width
            target = collapsed_width
        end_sizes = list(start_sizes)
        end_sizes[size_index] = target
        end_sizes[1] = max(1, end_sizes[1] + current_width - target)
        if panel is self.right_panel:
            self._set_activity_toggle(visible)
        if is_left:
            self.toggle_left_btn.setToolTip(
                f"{'Contraer' if visible else 'Expandir'} historial · {getattr(self, '_shortcuts', {}).get('toggle_history', 'Ctrl+B')} · Actividad {getattr(self, '_shortcuts', {}).get('toggle_activity', 'Ctrl+Shift+A')}"
            )
        animation = QVariantAnimation(self)
        animation.setDuration(220)
        animation.setStartValue(0.0)
        animation.setEndValue(1.0)
        animation.setEasingCurve(QEasingCurve.Type.InOutCubic)

        def resize(value) -> None:
            progress = float(value)
            self._set_splitter_sizes([
                round(start + (end - start) * progress)
                for start, end in zip(start_sizes, end_sizes)
            ])

        def finish() -> None:
            if self._panel_animations.get(panel) is not animation:
                return
            self._set_splitter_sizes(end_sizes)
            if not visible:
                panel.hide()
                if is_left:
                    self.left_rail.show()
            self._panel_animations.pop(panel, None)
            animation.deleteLater()

        animation.valueChanged.connect(resize)
        animation.finished.connect(finish)
        self._panel_animations[panel] = animation
        animation.start()

    def _toggle_left_panel(self, checked: bool) -> None:
        sizes = self.splitter.sizes()
        if self.left_panel.isVisible() and len(sizes) == 3 and sizes[0] > 54:
            self._saved_splitter_sizes[0] = sizes[0]
        self.toggle_left_btn.setChecked(checked)
        self._animate_panel(self.left_panel, checked, 0)

    def _toggle_right_panel(self, checked: bool) -> None:
        sizes = self.splitter.sizes()
        if self.right_panel.isVisible() and len(sizes) == 3 and sizes[2] > 0:
            self._saved_splitter_sizes[2] = sizes[2]
        self._animate_panel(self.right_panel, checked, 2)

    def _set_activity_toggle(self, visible: bool) -> None:
        button = getattr(self, "toggle_activity_btn", None)
        if button is None:
            return
        button.blockSignals(True)
        button.setChecked(visible)
        button.blockSignals(False)
        button.setToolTip(
            "Ocultar actividad y herramientas" if visible else "Mostrar actividad y herramientas"
        )

    def _restore_ui_state(self) -> None:
        geom = self._ui_settings.value("window/geometry")
        if geom is not None:
            self.restoreGeometry(geom)
        if self._ui_settings.value("window/maximized", False, type=bool):
            self.setWindowState(self.windowState() | Qt.WindowState.WindowMaximized)

        saved_sizes = self._ui_settings.value("splitter/sizes")
        if isinstance(saved_sizes, list) and len(saved_sizes) == 3:
            parsed = [int(x) for x in saved_sizes]
            if parsed[0] > 0:
                self._saved_splitter_sizes[0] = max(54, parsed[0])
            if parsed[1] > 0:
                self._saved_splitter_sizes[1] = parsed[1]
            if parsed[2] > 0:
                self._saved_splitter_sizes[2] = parsed[2]

        left_vis = self._ui_settings.value("panels/left_visible", True, type=bool)
        # The activity panel is intentionally collapsed at startup every time.
        right_vis = False
        self._apply_panel_visibility(left_vis, right_vis)

    def _save_ui_state(self) -> None:
        self._on_splitter_moved(0, 0)
        self._ui_settings.setValue("window/geometry", self.saveGeometry())
        self._ui_settings.setValue("window/maximized", self.isMaximized())
        self._ui_settings.setValue("splitter/sizes", self._saved_splitter_sizes)
        # isVisible() is false for children while the top-level window is hidden;
        # isHidden() reports the explicit panel state we need to persist.
        self._ui_settings.setValue("panels/left_visible", not self.left_panel.isHidden())
        self._ui_settings.setValue("panels/right_visible", not self.right_panel.isHidden())
        self._ui_settings.sync()

    def _refresh_model_badge(self, info=None, profile: str | None = None) -> None:
        info = info or self.service.get_model_info()
        state = "activo" if info.ready else "en espera"
        profile = profile or getattr(self.service, "active_model_profile", None)
        profile_label = f"{profile.upper()} · " if profile else ""
        self.model_badge.setText(
            f"{profile_label}{info.model_name} | {info.provider} | ctx {info.ctx_size} ({state})"
        )

    def _refresh_resources(self) -> None:
        snap = self.service.get_hardware_snapshot()
        gpu = snap["gpu"]
        if gpu.get("available"):
            gpu_txt = (
                f"GPU {int(gpu['gpu_util_percent'])}% | "
                f"VRAM {int(gpu['vram_used_mib'])}/{int(gpu['vram_total_mib'])} MiB | "
                f"{int(gpu['temperature_c'])}°C"
            )
        else:
            gpu_txt = "GPU N/D"
        self.resource_badge.setText(
            f"CPU {snap['cpu_percent']:.0f}% | RAM {snap['ram_used_gb']}/{snap['ram_total_gb']} GB | {gpu_txt}"
        )

    def _load_conversations(self, selected_id: str | None = None) -> None:
        if self._sidebar_mode == "projects":
            self._load_project_sidebar(selected_id)
            return
        try:
            convs = self.service.list_conversations(include_project=False, include_scheduled=False)
        except TypeError:
            convs = self.service.list_conversations()
            memory = getattr(self.service, "memory", None)
            lookup = getattr(memory, "get_project_for_conversation", None)
            if callable(lookup):
                convs = [conv for conv in convs if not lookup(conv.id)]
        ids = {conv.id for conv in convs}
        cid = selected_id or (self.current_conv_id if self.current_conv_id in ids else None)
        if cid not in ids:
            cid = None

        self.conv_list.blockSignals(True)
        self.conv_list.clear()
        ordered = sorted(convs, key=lambda c: not bool(getattr(c, "is_pinned", False)))
        for c in ordered:
            item = QListWidgetItem(c.title)
            if getattr(c, "is_pinned", False):
                item.setIcon(svg_icon("pin"))
            item.setData(Qt.ItemDataRole.UserRole, c.id)
            self.conv_list.addItem(item)
            if c.id == cid:
                self.conv_list.setCurrentItem(item)
        self.conv_list.blockSignals(False)
        if self._sidebar_mode == "scheduled":
            self._load_scheduled_sidebar(selected_id=cid)
            return
        if cid is None:
            self.current_conv_id = None
            self._show_draft_conversation()
            return
        self.current_conv_id = cid
        page = self._activate_chat_page(cid)
        if not page.rendered:
            self._render_conversation(cid, position_at_end=not page.has_saved_scroll)
        else:
            self._update_scroll_button(page)

    def _load_scheduled_sidebar(self, selected_id: str | None = None) -> None:
        entries = self.service.process_manager.list_scheduled_conversations()
        self.conv_list.blockSignals(True)
        self.conv_list.clear()
        selected = None
        for entry in entries:
            conversation_id = entry["conversation_id"]
            try:
                summary = next((item for item in self.service.list_conversations(include_scheduled=True) if item.id == conversation_id), None)
            except TypeError:
                summary = next((item for item in self.service.list_conversations() if item.id == conversation_id), None)
            title = summary.title if summary else (entry.get("name") or "Nueva programación")
            item = QListWidgetItem(title)
            item.setIcon(svg_icon("activity"))
            item.setData(Qt.ItemDataRole.UserRole, conversation_id)
            item.setData(Qt.ItemDataRole.UserRole + 1, "scheduled_chat")
            item.setData(Qt.ItemDataRole.UserRole + 2, entry.get("automation_id"))
            state = "Pendiente de configurar" if entry.get("automation_id") is None else "Activa" if entry.get("enabled") else "En pausa"
            item.setToolTip(f"Chat programado · {state}")
            self.conv_list.addItem(item)
            if conversation_id == selected_id or conversation_id == self.current_conv_id and selected_id is None:
                selected = item
        if not entries:
            empty = QListWidgetItem("Aún no hay chats programados. Crea uno para configurar una automatización.")
            empty.setFlags(Qt.ItemFlag.NoItemFlags)
            self.conv_list.addItem(empty)
        if selected is not None:
            self.conv_list.setCurrentItem(selected)
        else:
            self.conv_list.setCurrentRow(-1)
        self.conv_list.blockSignals(False)
        self._sidebar_mode = "scheduled"
        self._update_sidebar_mode_controls()
        if selected is not None:
            conversation_id = str(selected.data(Qt.ItemDataRole.UserRole))
            self._on_conversation_selected(selected)
        elif not entries:
            self.current_conv_id = None
            self._show_draft_conversation()

    def _ensure_sidebar_expanded(self) -> None:
        if not self.left_panel.isVisible():
            self._toggle_left_panel(True)

    def _show_conversations_mode(self) -> None:
        self._ensure_sidebar_expanded()
        self._sidebar_mode = "conversations"
        self._update_sidebar_mode_controls()
        self._load_conversations()

    def _show_scheduled_mode(self) -> None:
        self._ensure_sidebar_expanded()
        self._load_scheduled_sidebar()

    def _toggle_scheduled_mode(self) -> None:
        # Kept as a compatibility alias; Scheduled is a destination, never a toggle.
        self._show_scheduled_mode()

    def _on_projects_button_clicked(self) -> None:
        self._ensure_sidebar_expanded()
        if self._sidebar_mode == "projects":
            self._open_projects(create_new=True)
        else:
            self._load_project_sidebar()

    def _update_sidebar_mode_controls(self) -> None:
        if self._sidebar_mode == "conversations":
            self.left_title.setText("Conversaciones")
            self.projects_btn.setText("Proyectos")
            self.projects_btn.setIcon(svg_icon("folder"))
            self.projects_btn.setToolTip("Mostrar los chats organizados por proyecto")
            self.rail_projects_btn.setToolTip("Proyectos")
            self.rail_projects_btn.setAccessibleName("Proyectos")
            self.new_chat_btn.setText("Nueva conversación")
            self.new_chat_btn.setEnabled(True)
        elif self._sidebar_mode == "projects":
            self.left_title.setText("Proyectos")
            self.projects_btn.setText("Nuevo proyecto")
            self.projects_btn.setIcon(svg_icon("plus"))
            self.projects_btn.setToolTip("Crear un proyecto nuevo")
            self.rail_projects_btn.setToolTip("Nuevo proyecto")
            self.rail_projects_btn.setAccessibleName("Nuevo proyecto")
            self.new_chat_btn.setText("Nueva conversación aquí")
            self.new_chat_btn.setEnabled(self._active_project_id is not None)
        else:
            self.left_title.setText("Programados")
            self.projects_btn.setText("Proyectos")
            self.projects_btn.setIcon(svg_icon("folder"))
            self.projects_btn.setToolTip("Ir a Proyectos")
            self.rail_projects_btn.setToolTip("Proyectos")
            self.rail_projects_btn.setAccessibleName("Proyectos")
            self.new_chat_btn.setText("Nueva programación")
            self.new_chat_btn.setEnabled(True)

    def _load_project_sidebar(self, selected_id: str | None = None) -> None:
        projects = self.service.list_projects()
        project_ids = {str(project["id"]) for project in projects}
        self._collapsed_project_ids.intersection_update(project_ids)
        if self._active_project_id not in project_ids:
            self._active_project_id = str(projects[0]["id"]) if projects else None
        self.conv_list.blockSignals(True)
        self.conv_list.clear()
        selected_item = None
        for project in projects:
            project_id = str(project["id"])
            chats = self.service.list_project_conversations(project_id)
            collapsed = project_id in self._collapsed_project_ids
            group = QListWidgetItem(f"{'▸' if collapsed else '▾'}  {project.get('name', 'Proyecto')}  ·  {len(chats)} chats")
            group.setIcon(svg_icon("folder"))
            group.setData(Qt.ItemDataRole.UserRole, project_id)
            group.setData(Qt.ItemDataRole.UserRole + 1, "project")
            group.setToolTip("Clic para contraer o desplegar los chats. Clic derecho o doble clic para configurar el proyecto.")
            font = group.font()
            font.setBold(True)
            group.setFont(font)
            self.conv_list.addItem(group)
            if project_id == self._active_project_id:
                selected_item = group
            for chat in chats:
                item = QListWidgetItem(f"   {chat.title}")
                item.setData(Qt.ItemDataRole.UserRole, chat.id)
                item.setData(Qt.ItemDataRole.UserRole + 1, "project_chat")
                item.setData(Qt.ItemDataRole.UserRole + 2, project_id)
                item.setToolTip(f"Conversación de {project.get('name', 'proyecto')}")
                self.conv_list.addItem(item)
                item.setHidden(collapsed)
                self.conv_list.setRowHidden(self.conv_list.row(item), collapsed)
                if selected_id and chat.id == selected_id:
                    selected_item = item
                    self._active_project_id = project_id
        if not projects:
            empty = QListWidgetItem("Aún no hay proyectos. Usa «Nuevo proyecto» para crear uno.")
            empty.setFlags(Qt.ItemFlag.NoItemFlags)
            self.conv_list.addItem(empty)
            selected_item = None
        if selected_item is not None:
            self.conv_list.setCurrentItem(selected_item)
        else:
            self.conv_list.setCurrentRow(-1)
        self.conv_list.blockSignals(False)
        self._sidebar_mode = "projects"
        self._update_sidebar_mode_controls()
        self.new_chat_btn.setEnabled(self._active_project_id is not None)

    def _toggle_sidebar_mode(self) -> None:
        self._ensure_sidebar_expanded()
        if self._sidebar_mode == "projects":
            self._open_projects(create_new=True)
        else:
            self._load_project_sidebar()

    def _on_sidebar_item_double_clicked(self, item: QListWidgetItem) -> None:
        if item.data(Qt.ItemDataRole.UserRole + 1) == "project":
            self._active_project_id = str(item.data(Qt.ItemDataRole.UserRole))
            self._open_projects()

    def _on_sidebar_item_clicked(self, item: QListWidgetItem) -> None:
        if self._sidebar_mode != "projects" or item.data(Qt.ItemDataRole.UserRole + 1) != "project":
            return
        project_id = str(item.data(Qt.ItemDataRole.UserRole))
        if project_id in self._collapsed_project_ids:
            self._collapsed_project_ids.remove(project_id)
        else:
            self._collapsed_project_ids.add(project_id)
        self._load_project_sidebar()
        for row in range(self.conv_list.count()):
            candidate = self.conv_list.item(row)
            if candidate.data(Qt.ItemDataRole.UserRole + 1) == "project" and candidate.data(Qt.ItemDataRole.UserRole) == project_id:
                self.conv_list.setCurrentItem(candidate)
                break

    def _show_draft_conversation(self) -> None:
        draft_id = "__salacio_draft__"
        self.current_conv_id = None
        self.actions_list.clear()
        page = self._activate_chat_page(draft_id)
        if not page.rendered:
            welcome = QWidget()
            welcome_layout = QVBoxLayout(welcome)
            welcome_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
            brand = QLabel("Salacio")
            brand.setAlignment(Qt.AlignmentFlag.AlignCenter)
            brand.setStyleSheet("color:#D83B46; font-size:42px; font-weight:700; background:transparent;")
            welcome_layout.addWidget(brand)
            page.welcome_shortcuts = []
            for key, description in (("new_chat", "Nueva conversación"), ("toggle_history", "Mostrar u ocultar historial"), ("toggle_activity", "Mostrar u ocultar actividad"), ("search", "Buscar conversaciones"), ("settings", "Abrir configuración")):
                shortcut = QLabel()
                shortcut.shortcut_key = key
                shortcut.description = description
                page.welcome_shortcuts.append(shortcut)
                welcome_layout.addWidget(shortcut)
            self._update_welcome_shortcuts(page)
            page.layout.insertWidget(max(0, page.layout.count() - 1), welcome, stretch=1)
            page.rendered = True
        self.prompt_input.setFocus()

    def _update_welcome_shortcuts(self, page: ConversationChatPage) -> None:
        for line in getattr(page, "welcome_shortcuts", []):
            line.setText(f"{self._shortcuts.get(line.shortcut_key, SHORTCUTS[line.shortcut_key][2])}  —  {line.description}")
            line.setAlignment(Qt.AlignmentFlag.AlignCenter)
            line.setStyleSheet("color:#686A75; font-size:12px; background:transparent;")

    def _create_new_conversation(self) -> None:
        if self.worker is not None:
            return
        self._ensure_sidebar_expanded()
        if self._sidebar_mode == "projects":
            if not self._active_project_id:
                return
            self.current_conv_id = self.service.create_project_conversation(self._active_project_id)
            self._load_project_sidebar(selected_id=self.current_conv_id)
            self._render_conversation(self.current_conv_id, position_at_end=True)
            self.prompt_input.setFocus()
            return
        if self._sidebar_mode == "scheduled":
            self.current_conv_id = self.service.create_conversation("Nueva programación")
            self.service.process_manager.register_scheduled_conversation(self.current_conv_id)
            self._load_scheduled_sidebar(selected_id=self.current_conv_id)
            self._render_conversation(self.current_conv_id, position_at_end=True)
            self.prompt_input.setFocus()
            return
        self.prompt_input.clear()
        self._pending_attachments.clear()
        self._rebuild_attachment_chips()
        self.conv_list.blockSignals(True)
        self.conv_list.setCurrentRow(-1)
        self.conv_list.blockSignals(False)
        self._show_draft_conversation()

    def _open_projects(self, *, create_new: bool = False) -> None:
        selected_project_id = None if create_new else self._active_project_id
        dialog = ProjectsDialog(self.service, self.current_conv_id, self, selected_project_id=selected_project_id)
        dialog.exec()
        if dialog.created_conversation_id:
            self._load_project_sidebar(selected_id=dialog.created_conversation_id)
        elif self._sidebar_mode == "projects" or create_new:
            self._load_project_sidebar()
        else:
            self._load_conversations()

    def _open_extensions(self) -> None:
        ExtensionsDialog(self.service.extension_manager, self).exec()
        self._refresh_extension_sidebar()

    def _invoke_extension_tool_ui(self, name: str, arguments: dict[str, Any]):
        permissions = copy.copy(self.service.permissions)

        def approve(request: ApprovalRequest) -> bool:
            detail = json.dumps(request.arguments, ensure_ascii=False, indent=2, default=str)[:1800]
            return QMessageBox.question(
                self, "Autorizar acción de extensión",
                f"La extensión solicita una acción de riesgo {request.risk.value}:\n\n"
                f"{request.tool_name}\n{detail}\n\n¿Permitir esta operación?",
            ) == QMessageBox.StandardButton.Yes

        permissions.approval_callback = approve
        result, _risk, _elapsed = self.service.registry.execute(
            name, arguments, permissions, self.service.audit
        )
        return result

    def _refresh_extension_sidebar(self) -> None:
        ui_registry = getattr(self.service, "extension_ui", None)
        if ui_registry is None or not hasattr(self, "_extension_sidebar_layout"):
            return
        for layout in (self._extension_sidebar_layout, self._extension_rail_layout):
            while layout.count():
                item = layout.takeAt(0)
                widget = item.widget()
                if widget is not None:
                    widget.deleteLater()
        for item in ui_registry.sidebar_items.values():
            button = QPushButton(item.title)
            button.setMinimumHeight(38)
            button.setMinimumWidth(0)
            button.setIcon(svg_icon(item.icon))
            button.setToolTip(item.description or item.title)
            button.clicked.connect(lambda _checked=False, ext=item.extension_id, panel=item.panel_id: self._open_extension_panel(ext, panel))
            self._extension_sidebar_layout.addWidget(button)
            rail_button = QPushButton()
            rail_button.setFixedSize(40, 40)
            rail_button.setIcon(svg_icon(item.icon))
            rail_button.setToolTip(item.description or item.title)
            rail_button.setAccessibleName(item.title)
            rail_button.clicked.connect(lambda _checked=False, ext=item.extension_id, panel=item.panel_id: self._open_extension_panel(ext, panel))
            self._extension_rail_layout.addWidget(rail_button)

    def _open_extension_panel(self, extension_id: str, panel_id: str) -> None:
        ui_registry = getattr(self.service, "extension_ui", None)
        contribution = ui_registry.panels.get(f"{extension_id}:{panel_id}") if ui_registry else None
        if contribution is None:
            return
        try:
            content = contribution.factory(self)
            if isinstance(content, QDialog):
                dialog = content
            elif isinstance(content, QWidget):
                dialog = QDialog(self)
                dialog_layout = QVBoxLayout(dialog)
                dialog_layout.addWidget(content)
            else:
                raise TypeError("El factory del panel debe devolver un QWidget o QDialog.")
            dialog.setWindowTitle(contribution.title)
            dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
            ui_registry._open_dialogs.setdefault(extension_id, []).append(dialog)
            dialog.destroyed.connect(lambda _obj=None, ext=extension_id, dlg=dialog: ui_registry._open_dialogs.get(ext, []).remove(dlg) if dlg in ui_registry._open_dialogs.get(ext, []) else None)
            dialog.show()
        except Exception as exc:
            QMessageBox.warning(self, "No se pudo abrir la extensión", str(exc))

    def _open_extension_dialog(self, extension_id: str, dialog_id: str) -> None:
        ui_registry = getattr(self.service, "extension_ui", None)
        contribution = ui_registry.dialogs.get(f"{extension_id}:{dialog_id}") if ui_registry else None
        if contribution is None:
            return
        try:
            dialog = contribution.factory(self)
            if not isinstance(dialog, QDialog):
                raise TypeError("El factory del diálogo debe devolver un QDialog.")
            dialog.setParent(self, dialog.windowFlags())
            dialog.setWindowTitle(contribution.title)
            dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
            ui_registry._open_dialogs.setdefault(extension_id, []).append(dialog)
            dialog.destroyed.connect(lambda _obj=None, ext=extension_id, dlg=dialog: ui_registry._open_dialogs.get(ext, []).remove(dlg) if dlg in ui_registry._open_dialogs.get(ext, []) else None)
            dialog.show()
        except Exception as exc:
            QMessageBox.warning(self, "No se pudo abrir el diálogo", str(exc))

    def _choose_attachments(self) -> None:
        extensions = " ".join(f"*{ext}" for ext in sorted(SUPPORTED_EXTENSIONS))
        paths, _selected_filter = QFileDialog.getOpenFileNames(
            self, "Adjuntar archivos", "", f"Archivos compatibles ({extensions})"
        )
        self._add_attachment_paths(paths)

    def _add_clipboard_image(self, image: QImage) -> None:
        if image.isNull():
            return
        if (image.width() > MAX_IMAGE_DIMENSION or image.height() > MAX_IMAGE_DIMENSION
                or image.width() * image.height() > MAX_IMAGE_PIXELS):
            QMessageBox.warning(self, "No se pudo adjuntar", "La imagen supera el límite de resolución permitido.")
            return
        size = int(image.sizeInBytes())
        image_bytes = sum(item["size_bytes"] for item in self._pending_attachments if item["extension"] in {".png", ".jpg", ".jpeg", ".webp"})
        if len(self._pending_attachments) >= MAX_FILES or size > MAX_IMAGE_BYTES or image_bytes + size > MAX_IMAGE_TOTAL_BYTES:
            QMessageBox.warning(self, "No se pudo adjuntar", "La imagen excede los límites de cantidad o tamaño permitidos.")
            return
        key = uuid.uuid4().hex
        self._pending_attachments.append({
            "id": key, "path": None, "name": f"Captura_{len(self._pending_attachments) + 1}.png",
            "extension": ".png", "size_bytes": size, "image": image.copy(),
            "width": image.width(), "height": image.height(), "kind": "image",
        })
        self._rebuild_attachment_chips()

    def _add_attachment_paths(self, paths: list[str]) -> None:
        if not paths:
            return
        existing = {item["path"] for item in self._pending_attachments}
        additions: list[dict[str, Any]] = []
        current_bytes = sum(item["size_bytes"] for item in self._pending_attachments)
        for raw_path in paths:
            try:
                path = validate_attachment_paths([raw_path])[0]
                resolved = str(path)
                if resolved in existing:
                    continue
                size = path.stat().st_size
                is_image = path.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}
                if is_image and size > MAX_IMAGE_BYTES:
                    raise AttachmentError(f"{path.name} supera el límite de imagen de 12 MiB.")
                image_total = sum(item["size_bytes"] for item in self._pending_attachments if item["kind"] == "image")
                if is_image and image_total + sum(entry["size_bytes"] for entry in additions if entry["kind"] == "image") + size > MAX_IMAGE_TOTAL_BYTES:
                    raise AttachmentError("El tamaño combinado de las imágenes supera 30 MiB.")
                if len(self._pending_attachments) + len(additions) >= MAX_FILES:
                    raise AttachmentError(f"Se permiten como máximo {MAX_FILES} archivos por mensaje.")
                if current_bytes + sum(item["size_bytes"] for item in additions) + size > MAX_TOTAL_BYTES:
                    raise AttachmentError("El tamaño combinado supera el límite de 60 MiB.")
                preview_image = None
                image_size = None
                if is_image:
                    preview_image, image_size = _read_scaled_image(path=path, bounds=QSize(420, 300))
                    if preview_image is None:
                        raise AttachmentError(f"{path.name} está dañada o supera el límite de resolución permitido.")
                additions.append({
                    "id": resolved, "path": resolved, "name": path.name, "extension": path.suffix.lower(), "size_bytes": size,
                    "kind": "image" if path.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"} else "document",
                    "width": image_size.width() if image_size is not None and image_size.isValid() else None,
                    "height": image_size.height() if image_size is not None and image_size.isValid() else None,
                    "preview_image": preview_image,
                })
                existing.add(resolved)
            except (AttachmentError, OSError, ValueError) as exc:
                QMessageBox.warning(self, "No se pudo adjuntar", str(exc))
        if additions:
            self._pending_attachments.extend(additions)
            self._rebuild_attachment_chips()

    def _remove_pending_attachment(self, key: str) -> None:
        self._pending_attachments = [item for item in self._pending_attachments if item["id"] != key]
        self._rebuild_attachment_chips()

    def _rebuild_attachment_chips(self) -> None:
        while self.attachments_layout.count() > 1:
            item = self.attachments_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        for attachment in self._pending_attachments:
            chip = QFrame(self.attachments_row)
            chip.setObjectName("AttachmentChip")
            row = QHBoxLayout(chip)
            row.setContentsMargins(8, 3, 4, 3)
            row.setSpacing(6)
            size = attachment["size_bytes"]
            size_label = f"{size / 1024:.1f} KiB" if size < 1024 * 1024 else f"{size / (1024 * 1024):.1f} MiB"
            dimensions = f" · {attachment['width']}×{attachment['height']} px" if attachment.get("kind") == "image" and attachment.get("width") else ""
            label = QLabel(f"{attachment['name']}{dimensions} · {size_label}" if attachment.get("kind") == "image" else f"{attachment['name']} · {attachment['extension']} · {size_label}")
            label.setToolTip(attachment.get("path") or attachment["name"])
            row.addWidget(label)
            if attachment.get("kind") == "image":
                source = attachment.get("preview_image") or attachment.get("image")
                if isinstance(source, QImage):
                    pixmap = QPixmap.fromImage(source)
                else:
                    pixmap = QPixmap()
                if not pixmap.isNull():
                    thumb = ClickableImage(chip)
                    thumb.setFixedSize(70, 48)
                    thumb.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
                    thumb.setPixmap(_rounded_pixmap(pixmap, thumb.size(), 7))
                    thumb.clicked.connect(lambda image=pixmap: ImageViewer(image, self).exec())
                    row.addWidget(thumb)
            remove_btn = QPushButton()
            remove_btn.setIcon(svg_icon("close"))
            remove_btn.setObjectName("RemoveAttachmentBtn")
            remove_btn.setFixedSize(22, 22)
            remove_btn.clicked.connect(lambda _checked=False, p=attachment["id"]: self._remove_pending_attachment(p))
            row.addWidget(remove_btn)
            self.attachments_layout.insertWidget(self.attachments_layout.count() - 1, chip)
        self.attachments_row.setVisible(bool(self._pending_attachments))

    def _render_attachment_row(self) -> None:
        self._rebuild_attachment_chips()

    def _delete_current_conversation(self) -> None:
        item = self.conv_list.currentItem()
        conv_id = item.data(Qt.ItemDataRole.UserRole) if item else self.current_conv_id
        if not conv_id or self.worker is not None:
            return
        title = next((c.title for c in self.service.list_conversations() if c.id == conv_id), "esta conversación")
        answer = QMessageBox.question(
            self, "Eliminar conversación", f"¿Eliminar «{title}» y todo su historial?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self.service.delete_conversation(conv_id)
        page = self._chat_pages.pop(conv_id, None)
        if page is not None:
            self.chat_stack.removeWidget(page)
            page.deleteLater()
        if self.current_conv_id == conv_id:
            self.current_conv_id = None
        self._load_conversations()
        self.prompt_input.setFocus()

    def _show_conversation_menu(self, position) -> None:
        item = self.conv_list.itemAt(position)
        if item is None or item.data(Qt.ItemDataRole.UserRole) is None or self.worker is not None:
            return
        self.conv_list.setCurrentItem(item)
        kind = item.data(Qt.ItemDataRole.UserRole + 1)
        if kind == "project":
            self._active_project_id = str(item.data(Qt.ItemDataRole.UserRole))
            menu = QMenu(self)
            configure = menu.addAction(svg_icon("settings"), "Configuración del proyecto…")
            selected = menu.exec(self.conv_list.mapToGlobal(position))
            if selected is configure:
                self._open_projects()
            return
        conv_id = item.data(Qt.ItemDataRole.UserRole)
        summary = next((c for c in self.service.list_conversations() if c.id == conv_id), None)
        menu = QMenu(self)
        pin_action = menu.addAction(svg_icon("pin"), "Desfijar" if summary and getattr(summary, "is_pinned", False) else "Fijar")
        rename_action = menu.addAction(svg_icon("edit"), "Renombrar…")
        move_menu = menu.addMenu("Mover a")
        if kind in {"project_chat", "scheduled_chat"}:
            move_to_conversations = move_menu.addAction("Conversaciones")
            move_menu.addSeparator()
        else:
            move_to_conversations = None
        project_actions: dict[Any, str] = {}
        for project in self.service.list_projects():
            project_actions[move_menu.addAction(project["name"])] = str(project["id"])
        delete_action = menu.addAction(svg_icon("delete"), "Eliminar…")
        selected = menu.exec(self.conv_list.mapToGlobal(position))
        if selected is pin_action:
            self.service.set_conversation_pinned(conv_id, not bool(getattr(summary, "is_pinned", False)))
            self._refresh_active_sidebar(conv_id)
        elif selected is rename_action:
            current_name = summary.title if summary else ""
            name, accepted = QInputDialog.getText(self, "Renombrar conversación", "Nombre:", text=current_name)
            if accepted and name.strip():
                self.service.rename_conversation(conv_id, name)
                self._refresh_active_sidebar(conv_id)
        elif move_to_conversations is not None and selected is move_to_conversations:
            if kind == "scheduled_chat":
                self.service.process_manager.move_scheduled_conversation(conv_id)
            if kind == "project_chat":
                self.service.remove_conversation_from_project(conv_id)
            if self._sidebar_mode == "projects":
                self._load_project_sidebar()
            else:
                self._load_conversations(selected_id=conv_id)
        elif selected in project_actions:
            target_project_id = project_actions[selected]
            if kind == "scheduled_chat":
                self.service.process_manager.move_scheduled_conversation(conv_id)
            self.service.assign_conversation_to_project(target_project_id, conv_id)
            self._active_project_id = target_project_id
            if self._sidebar_mode == "projects":
                self._load_project_sidebar(selected_id=conv_id)
            else:
                self._load_conversations()
        elif selected is delete_action:
            self._delete_current_conversation()

    def _refresh_active_sidebar(self, selected_id: str | None = None) -> None:
        if self._sidebar_mode == "projects":
            self._load_project_sidebar(selected_id=selected_id)
        elif self._sidebar_mode == "scheduled":
            self._load_scheduled_sidebar(selected_id=selected_id)
        else:
            self._load_conversations(selected_id=selected_id)

    def _on_conversation_selected(self, current: QListWidgetItem | None) -> None:
        if current is None:
            return
        kind = current.data(Qt.ItemDataRole.UserRole + 1)
        if kind == "project":
            self._active_project_id = str(current.data(Qt.ItemDataRole.UserRole))
            self.new_chat_btn.setEnabled(True)
            return
        if kind == "project_chat":
            self._active_project_id = str(current.data(Qt.ItemDataRole.UserRole + 2))
        cid = current.data(Qt.ItemDataRole.UserRole)
        if cid:
            if cid not in self._open_conversation_ids:
                self._open_conversation_ids.append(cid)
            self.current_conv_id = cid
            page = self._activate_chat_page(cid)
            if not page.rendered:
                self._render_conversation(cid, position_at_end=not page.has_saved_scroll)
            else:
                self._update_scroll_button(page)

    def _animate_opacity(
        self, widget: QWidget, showing: bool, duration_ms: int = 160
    ) -> QPropertyAnimation | None:
        current = getattr(widget, "_opacity_animation", None)
        if getattr(widget, "_opacity_target", None) is showing:
            if current is None and widget.isVisible() == showing:
                return None
            if current is not None and (
                current.state() == QAbstractAnimation.State.Running or widget.isVisible() == showing
            ):
                return current
        effect = widget.graphicsEffect()
        if not isinstance(effect, QGraphicsOpacityEffect):
            effect = QGraphicsOpacityEffect(widget)
            widget.setGraphicsEffect(effect)
        old = getattr(widget, "_opacity_animation", None)
        if old is not None:
            old.stop()
            old.deleteLater()
        animation = QPropertyAnimation(effect, b"opacity", widget)
        animation.setDuration(duration_ms)
        animation.setEasingCurve(QEasingCurve.Type.OutCubic)
        animation.setStartValue(effect.opacity() if widget.isVisible() else (0.0 if showing else 1.0))
        animation.setEndValue(1.0 if showing else 0.0)
        if showing:
            widget.show()
        else:
            animation.finished.connect(widget.hide)
        widget._opacity_target = showing

        def cleanup() -> None:
            if getattr(widget, "_opacity_animation", None) is animation:
                widget._opacity_animation = None
            animation.deleteLater()

        animation.finished.connect(cleanup)
        widget._opacity_animation = animation
        animation.start()
        return animation

    def _make_message_card(self, speaker: str, text: str) -> MessageCard:
        card = MessageCard(speaker, text, self.chat_content)
        card.add_markdown(text)
        return card

    def _set_card_attachments(self, card: MessageCard, attachments: list[dict[str, Any]]) -> None:
        prepared = []
        for attachment in attachments:
            item = dict(attachment)
            if item.get("kind") == "image":
                pixmap = QPixmap()
                image = item.get("image")
                if isinstance(image, QImage):
                    pixmap = QPixmap.fromImage(image)
                elif item.get("path"):
                    preview, _size = _read_scaled_image(path=Path(str(item["path"])), bounds=QSize(900, 650))
                    if preview is not None:
                        pixmap = QPixmap.fromImage(preview)
                elif self.current_conv_id and item.get("id"):
                    stored = self.service.memory.get_attached_image(self.current_conv_id, str(item["id"]))
                    if stored and stored.get("data"):
                        preview, _size = _read_scaled_image(data=bytes(stored["data"]), bounds=QSize(900, 650))
                        if preview is not None:
                            pixmap = QPixmap.fromImage(preview)
                if not pixmap.isNull():
                    item["preview_pixmap"] = pixmap
            prepared.append(item)
        card.set_attachments(prepared)

    def _insert_message(self, card: MessageCard, animate: bool = False) -> None:
        page = self._active_chat_page
        if page is None:
            return
        available = max(1, page.scroll_area.viewport().width() - 16)
        if card.property("messageRole") == "user":
            self._fit_user_message_width(card, available)
            page.layout.insertWidget(max(0, page.layout.count() - 1), card, 0, Qt.AlignmentFlag.AlignRight)
        else:
            card.setMaximumWidth(16777215)
            page.layout.insertWidget(max(0, page.layout.count() - 1), card)
        for text_block in card.findChildren(RichTextBlock):
            text_block.setAcceptDrops(True)
            text_block.installEventFilter(self)
            self._chat_widget_page_ids[text_block] = page.conversation_id
        if animate:
            self._animate_opacity(card, True, 190)

    def _render_conversation(self, conv_id: str, position_at_end: bool = False) -> None:
        page = self._chat_pages.get(conv_id)
        if page is None or page is not self._active_chat_page:
            return
        if position_at_end:
            self._follow_bottom = True
            page.follow_bottom = True
        previous_value = page.scroll_area.verticalScrollBar().value()
        msgs = self.service.get_messages(conv_id)
        current_ids = {m.get("id") for m in msgs if m.get("id") is not None}
        last_assistant_id = next(
            (m.get("id") for m in reversed(msgs) if m.get("role") == "assistant"), None
        )

        # A streamed card is a transient view of partial output. Remove it before
        # reconciling persisted messages; the final answer gets a fresh widget built
        # from the stored content so no stale QTextDocument/layout state survives.
        if page.streaming_card is not None:
            page.layout.removeWidget(page.streaming_card)
            page.streaming_card.hide()
            page.streaming_card.deleteLater()
            page.streaming_card = None
            self._streaming_card = None

        for stale_id in set(page.message_widgets) - current_ids:
            stale = page.message_widgets.pop(stale_id)
            page.layout.removeWidget(stale)
            stale.hide()
            stale.deleteLater()

        for message in msgs:
            role = message.get("role")
            text = message.get("content") or ""
            if role not in ("user", "assistant") or not text:
                continue
            message_id = message.get("id")
            card = page.message_widgets.get(message_id)
            if card is None:
                reused_transient = False
                if (
                    role == "user" and page.pending_card is not None
                    and page.pending_card.raw_text == text
                ):
                    card = page.pending_card
                    page.pending_card = None
                    reused_transient = True
                else:
                    card = self._make_message_card("Tú" if role == "user" else self.assistant_name, text)
                card.setProperty("messageId", message_id)
                if reused_transient:
                    card.set_message("Tú" if role == "user" else self.assistant_name, text)
                self._set_card_attachments(card, message.get("attachments", []))
                if role == "user":
                    action = card.add_action(
                        "Editar",
                        lambda _checked=False, mid=message_id: self._edit_user_message(mid),
                        "MessageEditBtn",
                    )
                    action.setToolTip("Editar y reenviar")
                    action.setEnabled(not self._generation_active)
                if (
                    role == "assistant" and message_id == last_assistant_id
                    and msgs and msgs[-1].get("id") == last_assistant_id
                ):
                    action = card.add_action(
                        "Regenerar",
                        lambda _checked=False, mid=message_id: self._regenerate_answer(mid),
                        "MessageRegenerateBtn",
                    )
                    action.setEnabled(not self._generation_active)
                page.message_widgets[message_id] = card
                self._message_widgets = page.message_widgets
                self._rendered_message_ids = page.rendered_ids
                if not reused_transient:
                    self._insert_message(
                        card,
                        animate=message_id == msgs[-1].get("id") and message_id not in page.rendered_ids,
                    )
            elif card.raw_text != text:
                card.set_message("Tú" if role == "user" else self.assistant_name, text)
                self._set_card_attachments(card, message.get("attachments", []))

        should_show_pending = bool(
            self._pending_user_message
            and (not msgs or msgs[-1].get("role") != "user" or msgs[-1].get("content") != self._pending_user_message)
        )
        if should_show_pending and page.pending_card is None:
            page.pending_card = self._make_message_card("Tú", self._pending_user_message or "")
            self._set_card_attachments(page.pending_card, self._pending_attachments)
            self._insert_message(page.pending_card, animate=True)
        elif should_show_pending and page.pending_card is not None:
            page.pending_card.set_message("Tú", self._pending_user_message or "")
            self._set_card_attachments(page.pending_card, self._pending_attachments)
        elif not should_show_pending and page.pending_card is not None:
            page.layout.removeWidget(page.pending_card)
            page.pending_card.hide()
            page.pending_card.deleteLater()
            page.pending_card = None

        page.streaming_card = None
        self._streaming_card = None

        page.rendered_ids = current_ids
        self._rendered_message_ids = page.rendered_ids
        page.rendered = True
        self._refresh_activity_events(conv_id)
        page.layout.activate()
        page.content.adjustSize()
        self._update_message_widths()
        if page.has_saved_scroll and not position_at_end:
            previous_value = page.scroll_anchor_value
            page.has_saved_scroll = False
        self._schedule_scroll_sync(previous_value, page)

    def _refresh_activity_events(self, conv_id: str) -> None:
        self.actions_list.clear()
        for event in reversed(self.service.get_recent_tool_events(conv_id)):
            item = QListWidgetItem(
                f"[{event['risk_level'].upper()}] {event['tool_name']} ({event['elapsed_ms']} ms)\n"
                f"   {event['summary']}"
            )
            item.setIcon(svg_icon("check" if event["ok"] else "error"))
            self.actions_list.addItem(item)

    def _schedule_scroll_sync(
        self, anchor_value: int | None = None, page: ConversationChatPage | None = None
    ) -> None:
        page = page or self._active_chat_page
        if page is None:
            return
        if anchor_value is not None:
            page.scroll_anchor_value = anchor_value
        page.scroll_user_generation_at_sync = page.scroll_user_generation
        if page is self._active_chat_page:
            self._scroll_anchor_value = page.scroll_anchor_value
            self._scroll_user_generation_at_sync = page.scroll_user_generation_at_sync
        if page.scroll_sync_pending:
            return
        page.scroll_sync_pending = True
        if page is self._active_chat_page:
            self._scroll_sync_pending = True

        def sync_after_layout() -> None:
            page.scroll_sync_pending = False
            if page is self._active_chat_page:
                self._scroll_sync_pending = False
            if not page.isVisible():
                page.scroll_sync_deferred = True
                return
            bar = page.scroll_area.verticalScrollBar()
            page.layout.activate()
            page.content.adjustSize()
            maximum = bar.maximum()
            if page.follow_bottom:
                if (
                    page.scroll_animation is not None
                    and page.scroll_animation.state() == QAbstractAnimation.State.Running
                ):
                    page.scroll_animation.setEndValue(maximum)
                else:
                    page.programmatic_scroll = True
                    bar.setValue(maximum)
                    page.programmatic_scroll = False
            elif page.scroll_user_generation_at_sync == page.scroll_user_generation:
                page.programmatic_scroll = True
                bar.setValue(min(page.scroll_anchor_value, maximum))
                page.programmatic_scroll = False
            if page is self._active_chat_page:
                self._programmatic_scroll = page.programmatic_scroll
                self._update_scroll_button(page)
            else:
                self._update_scroll_button(page)

        # RichTextBlock can emit a second document-size update after wrapping;
        # defer briefly so the scroll range has settled before following it.
        QTimer.singleShot(10, sync_after_layout)

    def _update_scroll_button(self, page: ConversationChatPage | None = None) -> None:
        page = page or self._active_chat_page
        if page is None:
            return
        sb = page.scroll_area.verticalScrollBar()
        has_new_content_below = (
            not page.follow_bottom
            and sb.maximum() - sb.value() > self._SCROLL_BOTTOM_MARGIN_PX
        )
        if has_new_content_below:
            self._position_scroll_button(page)
            page.scroll_button.raise_()
            self._animate_opacity(page.scroll_button, True, 140)
        elif page.scroll_button.isVisible():
            self._animate_opacity(page.scroll_button, False, 140)
        if page is self._active_chat_page:
            self._update_context_indicator(page)

    def _update_context_indicator(self, page: ConversationChatPage | None = None) -> None:
        page = page or self._active_chat_page
        if page is None or not page.conversation_id or page.conversation_id == "__salacio_draft__":
            if page is not None:
                page.context_line.hide()
            return
        try:
            settings = self.service.settings
            raw_messages = self.service.get_messages(page.conversation_id)
            history_limit = int(getattr(settings.memory, "max_history_messages", 30))
            raw_history = [
                {key: value for key, value in message.items() if key in {"role", "content", "tool_calls", "tool_call_id", "name"}}
                for message in raw_messages[-history_limit:]
            ]
            messages = _sanitize_history(raw_history)
            prompt = build_system_prompt(settings, self.service.memory)
            tool_schemas = self.service.orchestrator.registry.to_openai_schemas()
            limit = max(1, int(settings.llm.ctx_size))
            reserved = int(settings.llm.max_tokens)
            effective_limit = min(14000, max(512, limit - reserved - 256))
            model_messages = [{"role": "system", "content": prompt}, *messages]
            draft_text = self.prompt_input.toPlainText().strip() or (self._pending_user_message or "")
            attachment_names = ", ".join(str(item.get("name", "adjunto")) for item in self._pending_attachments)
            if not draft_text and attachment_names:
                draft_text = "Analiza los archivos adjuntos."
            content = draft_text + (f"\n[Adjuntos pendientes: {attachment_names}]" if attachment_names else "")
            model_messages.append({"role": "user", "content": content})
            try:
                fitted_base = fit_messages_to_context(model_messages, tool_schemas, effective_limit)
                base_used = estimate_context_tokens(fitted_base, tool_schemas)
            except ContextBudgetError:
                fitted_base = model_messages
                base_used = effective_limit + 1
            docs = self.service.memory.list_attached_documents(page.conversation_id)
            latest_user = next((message for message in reversed(raw_messages[-history_limit:]) if message.get("role") == "user"), {})
            current_ids = {
                str(item.get("id")) for item in latest_user.get("attachments", []) if item.get("id")
            }
            processed_docs = [ProcessedAttachment(
                id=str(doc["id"]), name=doc["name"], extension=doc["extension"],
                size_bytes=doc["size_bytes"],
                sections=[DocumentSection(**section) for section in doc["sections"]],
                kind=doc.get("kind", "document"), width=doc.get("width"), height=doc.get("height"),
                ocr_status=doc.get("ocr_status"), ocr_error=doc.get("ocr_error", ""),
            ) for doc in docs]
            attachment_context = build_attachment_context(processed_docs, min(12000, max(0, effective_limit - base_used) * 3), full_content_ids=current_ids)
            if attachment_context and model_messages:
                last_user = next((i for i in range(len(model_messages) - 1, -1, -1) if model_messages[i].get("role") == "user"), None)
                if last_user is not None:
                    model_messages[last_user]["content"] = str(model_messages[last_user].get("content", "")) + "\n\n" + attachment_context
            try:
                actual_messages = fit_messages_to_context(model_messages, tool_schemas, effective_limit)
                used = estimate_context_tokens(actual_messages, tool_schemas)
            except ContextBudgetError:
                used = estimate_context_tokens(model_messages, tool_schemas)
            context_percent = max(0, round(used * 100 / limit))
            budget_percent = max(0, round(used * 100 / effective_limit))
            page.context_line.setFixedWidth(round(page.scroll_area.viewport().width() * min(100, context_percent) / 100))
            page.context_line.setToolTip(f"Contexto total estimado: {context_percent}% ({used:,}/{limit:,} tokens). Presupuesto de entrada: {budget_percent}% ({effective_limit:,} tokens); reserva {reserved:,} tokens para la respuesta. El conteo es aproximado y el formato del backend puede variar.")
            page.context_line.show()
            page.context_line.raise_()
            show_continue = budget_percent >= 85
            page.continue_button.setVisible(show_continue)
            if show_continue:
                self._position_scroll_button(page)
                page.continue_button.raise_()
            page.context_line.setStyleSheet("background:#D83B46; border:0;")
        except Exception:
            page.context_line.hide()
            page.continue_button.hide()

    def _continue_in_new_chat(self, parent_id: str) -> None:
        if self.worker is not None or not hasattr(self.service, "memory"):
            return
        try:
            messages = self.service.get_messages(parent_id)
            pending_text = self.prompt_input.toPlainText().strip()
            last_user = next((str(message.get("content", "")).strip() for message in reversed(messages) if message.get("role") == "user"), "")
            if pending_text and pending_text != last_user:
                names = ", ".join(str(item.get("name", "adjunto")) for item in self._pending_attachments)
                content = pending_text + (f"\n[Adjuntos aún no enviados: {names}]" if names else "")
                messages.append({"role": "user", "content": content})
            user_messages = [m for m in messages if m.get("role") == "user" and m.get("content", "").strip()]
            if not user_messages:
                return
            summaries = self.service.list_conversations()
            root_id = parent_id
            visited: set[str] = set()
            while root_id not in visited:
                visited.add(root_id)
                ancestor = self.service.memory.get_conversation_parent(root_id)
                if not ancestor:
                    break
                root_id = ancestor
            original = next((item for item in summaries if item.id == root_id), None)
            base = original.title if original else "Conversación"
            previous = {item.title for item in summaries}
            index = 2
            while f"{base} ({index})" in previous:
                index += 1
            title = f"{base} ({index})"
            objective = str(user_messages[0].get("content", "")).strip()
            user_recent = [m for m in user_messages[-8:]]
            assistant_recent = [m for m in messages if m.get("role") == "assistant" and str(m.get("content", "")).strip()][-6:]
            tool_recent = [m for m in messages if m.get("role") == "tool" and str(m.get("content", "")).strip()][-3:]
            transcript = "\n".join(str(m.get("content", "")) for m in messages)
            file_refs = sorted(set(re.findall(r"(?i)(?:[\w. -]+[\\/])?[\w.-]+\.(?:py|js|ts|tsx|json|ya?ml|md|pdf|docx?|xlsx?|csv)", transcript)))[:20]
            lines = [
                "Continuación de una conversación anterior.",
                "",
                "Objetivo principal (mensaje inicial del usuario):",
                objective[:700],
                "",
                "Instrucciones, preferencias y hechos expresados por el usuario:",
            ]
            lines.extend(f"- {str(message.get('content', '')).strip()[:380]}" for message in user_recent)
            lines.extend(["", "Respuestas y soluciones previas del asistente (no verificadas independientemente):"])
            lines.extend(f"- {str(message.get('content', '')).strip()[:380]}" for message in assistant_recent)
            lines.extend(["", "Resultados de herramientas recientes:"])
            lines.extend(f"- {str(message.get('name') or 'herramienta')}: {str(message.get('content', '')).strip()[:300]}" for message in tool_recent)
            lines.extend(["", "Archivos mencionados:"])
            lines.append("- " + ", ".join(file_refs) if file_refs else "- No se detectaron nombres de archivo en el historial.")
            lines.extend([
                "",
                "Estado: los extractos anteriores conservan el contexto reciente; no se dedujeron hipótesis ni resultados.",
                "Próximo paso recomendado: continuar con la solicitud más reciente del usuario.",
                f"Chat de origen: {base} (referencia interna {parent_id}).",
            ])
            summary = "\n".join(lines)[:6500]
            child_id = self.service.memory.create_continuation(parent_id, title, summary)
            self._load_conversations(selected_id=child_id)
            self._open_conversation_ids.append(child_id)
            self.prompt_input.clear()
        except Exception as exc:
            QMessageBox.warning(self, "No se pudo continuar", f"No se creó un chat nuevo. {exc}")

    def _on_stream_flush(self, accumulated_text: str) -> None:
        if not accumulated_text or not self.current_conv_id or self._active_chat_page is None:
            return
        page = self._active_chat_page
        if page.streaming_card is None:
            page.streaming_card = self._make_message_card(
                f"{self.assistant_name} (generando...)", accumulated_text
            )
            self._streaming_card = page.streaming_card
            self._insert_message(page.streaming_card, animate=False)
        else:
            page.streaming_card.set_message(f"{self.assistant_name} (generando...)", accumulated_text)
            self._streaming_card = page.streaming_card
        for text_block in page.streaming_card.findChildren(RichTextBlock):
            text_block.setAcceptDrops(True)
            text_block.installEventFilter(self)
            self._chat_widget_page_ids[text_block] = page.conversation_id
        page.streaming_card.body_layout.activate()
        page.streaming_card.layout().activate()
        page.layout.activate()
        page.content.adjustSize()
        self._schedule_scroll_sync(page.scroll_area.verticalScrollBar().value(), page)

    def _set_status(self, text: str, dot_color: str = "#22c55e") -> None:
        self.status_label.setText(text)
        if dot_color != self._status_color:
            effect = self.status_dot.graphicsEffect()
            if not isinstance(effect, QGraphicsOpacityEffect):
                effect = QGraphicsOpacityEffect(self.status_dot)
                self.status_dot.setGraphicsEffect(effect)
            if self._status_animation is not None:
                self._status_animation.stop()
                self._status_animation.deleteLater()
            fade_out = QPropertyAnimation(effect, b"opacity", self.status_dot)
            fade_out.setDuration(75)
            fade_out.setStartValue(effect.opacity())
            fade_out.setEndValue(0.45)

            def switch_color() -> None:
                self._status_color = dot_color
                self.status_dot.setStyleSheet(f"color: {dot_color}; font-size: 14px;")
                fade_in = QPropertyAnimation(effect, b"opacity", self.status_dot)
                fade_in.setDuration(100)
                fade_in.setStartValue(0.45)
                fade_in.setEndValue(1.0)
                self._status_animation = fade_in

                def cleanup_fade_in() -> None:
                    if self._status_animation is fade_in:
                        self._status_animation = None
                    fade_in.deleteLater()

                fade_in.finished.connect(cleanup_fade_in)
                fade_in.start()

            fade_out.finished.connect(switch_color)
            fade_out.finished.connect(fade_out.deleteLater)
            self._status_animation = fade_out
            fade_out.start()
        elif self.status_label.text() != text:
            self.status_dot.setStyleSheet(f"color: {dot_color}; font-size: 14px;")

    def _set_busy(self, busy: bool, status_text: str) -> None:
        self._generation_active = busy
        self.send_btn.setEnabled(True)
        self.send_btn.setIcon(svg_icon("stop") if busy else svg_icon("send", "#FFFFFF"))
        self.send_btn.setToolTip("Detener generación" if busy else "Enviar mensaje")
        self.send_btn.setAccessibleName(self.send_btn.toolTip())
        self.new_chat_btn.setEnabled(not busy)
        self.attach_btn.setEnabled(not busy)
        self.conv_list.setEnabled(not busy)
        self.stop_btn.setEnabled(busy)
        for card in self._message_widgets.values():
            for button in card.findChildren(QPushButton):
                if button.objectName() in ("MessageEditBtn", "MessageRegenerateBtn"):
                    button.setEnabled(not busy)
        self._set_status(status_text, "#f59e0b" if busy else "#22c55e")

    def _send_or_stop(self) -> None:
        if self.worker is not None:
            self._stop_current_task()
        else:
            self._send_prompt()

    def _toggle_voice_recording(self) -> None:
        if self._voice_recorder is not None and self._voice_recorder.recorderState() == QMediaRecorder.RecorderState.RecordingState:
            self._voice_recorder.stop()
            self.voice_btn.setToolTip("Iniciar dictado por voz")
            self.voice_btn.setAccessibleName(self.voice_btn.toolTip())
            QTimer.singleShot(200, self._on_dictation_recorded)
            return
        if self._voice_worker is not None:
            return
        model_path = self.service.settings.resolve_path(self.service.settings.voice.stt_model_path) if self.service.settings.voice.stt_model_path else None
        if model_path is None or not model_path.is_dir():
            QMessageBox.information(self, "Dictado por voz", "Selecciona en Configuración una carpeta local de faster-whisper. Salacio no descarga modelos automáticamente.")
            return
        microphone = QMediaDevices.defaultAudioInput()
        if microphone.isNull():
            QMessageBox.warning(self, "Micrófono no disponible", "Windows no informó un micrófono disponible para grabar.")
            return
        try:
            import os
            fd, audio_path = tempfile.mkstemp(prefix="salacio-dictation-", suffix=".wav")
            os.close(fd)
            self._voice_recording_path = audio_path
            self._voice_capture = QMediaCaptureSession(self)
            self._voice_audio_input = QAudioInput(microphone, self)
            self._voice_recorder = QMediaRecorder(self)
            self._voice_capture.setAudioInput(self._voice_audio_input)
            self._voice_capture.setRecorder(self._voice_recorder)
            media_format = QMediaFormat()
            media_format.setFileFormat(QMediaFormat.FileFormat.Wave)
            self._voice_recorder.setMediaFormat(media_format)
            self._voice_recorder.setOutputLocation(QUrl.fromLocalFile(audio_path))
            self._voice_recorder.record()
            QTimer.singleShot(500, self._poll_voice_recorder)
            self.voice_btn.setToolTip("Detener dictado y transcribir")
            self.voice_btn.setAccessibleName(self.voice_btn.toolTip())
            self._set_status("Grabando dictado…", "#f59e0b")
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self, "No se pudo iniciar el micrófono", str(exc))

    def _on_voice_recorder_state(self, state: QMediaRecorder.RecorderState) -> None:
        if state == QMediaRecorder.RecorderState.StoppedState and self._voice_recording_path:
            QTimer.singleShot(250, self._on_dictation_recorded)

    def _poll_voice_recorder(self) -> None:
        recorder = self._voice_recorder
        if recorder is None or not self._voice_recording_path:
            return
        if recorder.error() != QMediaRecorder.Error.NoError:
            self._on_voice_recorder_error(recorder.error(), recorder.errorString())
            return
        if recorder.recorderState() == QMediaRecorder.RecorderState.RecordingState:
            QTimer.singleShot(500, self._poll_voice_recorder)

    def _on_voice_recorder_error(self, _error: QMediaRecorder.Error, message: str) -> None:
        if self._voice_recorder is not None:
            self._voice_recorder.stop()
        path, self._voice_recording_path = self._voice_recording_path, None
        if path:
            QTimer.singleShot(300, lambda target=path: self._delete_audio_file(target))
        self._voice_recorder = None
        self._voice_audio_input = None
        self._voice_capture = None
        self.voice_btn.setToolTip("Iniciar dictado por voz")
        self.voice_btn.setAccessibleName(self.voice_btn.toolTip())
        self._set_status("No se pudo grabar el dictado", "#D83B46")
        self.service.audit.log_event("voice_input_error", {"error": message})
        QMessageBox.warning(self, "No se pudo grabar el dictado", message)

    def _on_dictation_recorded(self) -> None:
        if (self._voice_recorder is not None
                and self._voice_recorder.recorderState() != QMediaRecorder.RecorderState.StoppedState):
            QTimer.singleShot(150, self._on_dictation_recorded)
            return
        path, self._voice_recording_path = self._voice_recording_path, None
        self._voice_recorder = None
        self._voice_audio_input = None
        self._voice_capture = None
        if not path:
            return
        voice = self.service.settings.voice
        worker = TranscriptionWorker(path, self.service.settings.resolve_path(voice.stt_model_path), voice.stt_device)
        self._voice_worker = worker
        worker.completed.connect(self._insert_dictation)
        worker.failed.connect(self._dictation_failed)
        worker.finished.connect(lambda: self._cleanup_dictation_worker(worker, path))
        self._set_status("Transcribiendo en el equipo…", "#f59e0b")
        worker.start()

    def _insert_dictation(self, text: str) -> None:
        current = self.prompt_input.toPlainText().rstrip()
        self.prompt_input.setPlainText(f"{current}{' ' if current else ''}{text}")
        self.prompt_input.setFocus()
        self.prompt_input.moveCursor(QTextCursor.MoveOperation.End)
        self._set_status("Dictado listo para revisar", "#22c55e")

    def _dictation_failed(self, message: str) -> None:
        QMessageBox.warning(self, "Error de dictado", message)
        self._set_status("Dictado no disponible", "#D83B46")

    def _cleanup_dictation_worker(self, worker: TranscriptionWorker, audio_path: str) -> None:
        if self._voice_worker is worker:
            self._voice_worker = None
        try:
            Path(audio_path).unlink(missing_ok=True)
        except OSError:
            pass

    def _stop_speech(self) -> None:
        self._speech_cancel_requested = True
        if self._speech_output is not None:
            self._speech_output.stop()
            self._speech_output.setSource(QUrl())
        self._release_speech_file(delay_ms=350)
        self.speech_stop_btn.hide()

    def _speak_response(self, text: str) -> None:
        speech_text = _markdown_to_speech_text(text)
        if not self.service.settings.voice.tts_enabled or not speech_text:
            return
        if self._speech_worker is not None:
            self._speech_cancel_requested = True
            return
        voice = self.service.settings.voice
        try:
            self._speech_cancel_requested = False
            model_path = self.service.settings.resolve_path(voice.tts_model_path)
            worker = SpeechSynthesisWorker(speech_text, model_path, voice.speech_rate, voice.volume)
            self._speech_worker = worker
            worker.completed.connect(self._play_synthesized_speech)
            worker.failed.connect(self._speech_synthesis_failed)
            worker.finished.connect(lambda w=worker: self._clear_speech_worker(w))
            worker.start()
            self.speech_stop_btn.show()
        except Exception as exc:  # noqa: BLE001 - speech backend is optional
            self.service.audit.log_event("voice_output_error", {"error": str(exc)})
            self.speech_stop_btn.hide()

    def _play_synthesized_speech(self, audio_path: str) -> None:
        if self._speech_cancel_requested:
            self._delete_audio_file(audio_path)
            return
        if self._speech_playback_path and self._speech_playback_path != audio_path:
            self._release_speech_file(delay_ms=350)
        self._speech_playback_path = audio_path
        self._speech_audio_output.setVolume(max(0.0, min(1.0, self.service.settings.voice.volume / 100)))
        self._speech_output.setSource(QUrl.fromLocalFile(audio_path))
        self._speech_output.play()

    def _clear_speech_worker(self, worker: SpeechSynthesisWorker) -> None:
        if self._speech_worker is worker:
            self._speech_worker = None

    def _speech_synthesis_failed(self, message: str) -> None:
        self.service.audit.log_event("voice_output_error", {"error": message})
        self._set_status("No se pudo sintetizar la respuesta", "#D83B46")
        self.speech_stop_btn.hide()

    def _on_speech_playback_state(self, state) -> None:
        if state == QMediaPlayer.PlaybackState.StoppedState and self._speech_output.mediaStatus() == QMediaPlayer.MediaStatus.EndOfMedia:
            self._release_speech_file(delay_ms=350)
            self.speech_stop_btn.hide()

    def _on_speech_playback_error(self, error, message: str) -> None:
        if error != QMediaPlayer.Error.NoError:
            self.service.audit.log_event("voice_playback_error", {"error": message})
            if self._speech_output is not None:
                self._speech_output.stop()
                self._speech_output.setSource(QUrl())
            self._release_speech_file(delay_ms=350)
            self.speech_stop_btn.hide()

    def _release_speech_file(self, delay_ms: int = 0) -> None:
        path, self._speech_playback_path = self._speech_playback_path, None
        if path:
            QTimer.singleShot(max(0, delay_ms), lambda target=path: self._delete_audio_file(target))

    @staticmethod
    def _delete_audio_file(path: str, retries: int = 3) -> None:
        try:
            Path(path).unlink(missing_ok=True)
        except OSError:
            # Qt/Windows may keep the last audio handle briefly after stop().
            if retries > 0:
                QTimer.singleShot(
                    500,
                    lambda target=path, remaining=retries - 1: SalacioMainWindow._delete_audio_file(target, remaining),
                )

    def _send_prompt(self) -> None:
        if self.worker is not None or self.model_switch_worker is not None:
            return
        text = self.prompt_input.toPlainText().strip()
        if not text and not self._pending_attachments:
            return
        if text.casefold() == "/exit":
            self.prompt_input.clear()
            self.slash_popup.hide()
            self._quit_from_tray()
            return
        mode_command = re.fullmatch(r"/modo(?:\s+(normal|pro|actual))?", text, flags=re.IGNORECASE)
        if mode_command:
            target = (mode_command.group(1) or "actual").casefold()
            if self._pending_attachments:
                QMessageBox.information(
                    self, "Comando de modo", "Quita los adjuntos antes de cambiar o consultar el modelo."
                )
                return
            self.prompt_input.clear()
            self.slash_popup.hide()
            if target == "actual":
                info = self.service.get_model_info()
                profile = getattr(self.service, "active_model_profile", "desconocido")
                QMessageBox.information(
                    self,
                    "Modelo activo",
                    f"Modo: {profile}\nModelo: {info.model_name}\nEstado: {'listo' if info.ready else 'en espera'}",
                )
                return
            if not bool(getattr(getattr(self.service.settings, "llm", None), "multimodel_enabled", False)):
                QMessageBox.information(
                    self, "Multimodelo desactivado",
                    "Activa el modo multimodelo en Configuración para cambiar entre /modo normal y /modo pro.",
                )
                return
            profiles = getattr(getattr(getattr(self.service, "settings", None), "llm", None), "profiles", {})
            if target == "pro" and target not in profiles:
                QMessageBox.information(
                    self,
                    "Modo Pro no disponible",
                    "No hay un modelo Pro configurado. Asigna un modelo compatible en Configuración cuando esté disponible.",
                )
                return
            self._start_model_switch(target)
            return
        ui_registry = getattr(self.service, "extension_ui", None)
        if ui_registry is not None:
            command_name = text.split(maxsplit=1)[0].casefold()
            contribution = ui_registry.commands.get(command_name)
            if contribution is not None and (text == command_name or text[len(command_name):].startswith(" ")):
                arguments = text[len(command_name):].strip()
                try:
                    if hasattr(self.service, "audit"):
                        self.service.audit.log_event("extension_command_invoked", {"extension_id": contribution.extension_id, "command": command_name})
                    contribution.callback(arguments)
                except Exception as exc:
                    QMessageBox.warning(self, "Comando de extensión", str(exc))
                self.prompt_input.clear()
                self.slash_popup.hide()
                return
        if self._pending_attachments:
            text = text or "Analiza los archivos adjuntos."
        if hasattr(self.service, "orchestrator") and hasattr(self.service, "memory"):
            settings = self.service.settings
            effective_limit = min(14000, max(512, settings.llm.ctx_size - settings.llm.max_tokens - 256))
            prompt = build_system_prompt(settings, self.service.memory)
            history = self.service.get_messages(self.current_conv_id) if self.current_conv_id else []
            history = history[-settings.memory.max_history_messages:]
            history = [{key: value for key, value in message.items() if key in {"role", "content", "tool_calls", "tool_call_id", "name"}} for message in history]
            messages = [{"role": "system", "content": prompt}, *history, {"role": "user", "content": text}]
            tool_schemas = self.service.orchestrator.registry.to_openai_schemas()
            try:
                fitted = fit_messages_to_context(messages, tool_schemas, effective_limit)
                estimated = estimate_context_tokens(fitted, tool_schemas)
            except ContextBudgetError:
                estimated = effective_limit + 1
            if estimated > effective_limit:
                QMessageBox.warning(self, "Contexto completo", f"La solicitud excedería el presupuesto aproximado del modelo ({estimated:,}/{effective_limit:,} tokens de entrada, con {settings.llm.max_tokens:,} reservados para la respuesta). Continúa en otro chat o reduce los adjuntos.")
                return
        if self.current_conv_id is None:
            create_conversation = getattr(self.service, "create_conversation", None)
            if callable(create_conversation):
                self.current_conv_id = create_conversation("Nueva conversación")
                self._load_conversations(selected_id=self.current_conv_id)
            else:
                existing = self.service.list_conversations()
                if existing:
                    self.current_conv_id = existing[0].id
                else:
                    return
        attachment_paths = [item["path"] for item in self._pending_attachments if item.get("path")]
        clipboard_images = [(item["name"], item["image"].copy()) for item in self._pending_attachments if item.get("image") is not None]
        self.prompt_input.clear()
        self.prompt_input.setFocus()

        self._start_generation(text, attachment_paths=attachment_paths, clipboard_images=clipboard_images)

    def _start_model_switch(self, profile_name: str) -> None:
        if self.model_switch_worker is not None or self.worker is not None:
            return
        self._set_status(f"Cambiando al modo {profile_name.upper()}...", "#f59e0b")
        self.prompt_input.setEnabled(False)
        self.send_btn.setEnabled(False)
        self.attach_btn.setEnabled(False)
        self.new_chat_btn.setEnabled(False)
        self.conv_list.setEnabled(False)
        worker = ModelSwitchWorker(self.service, profile_name)
        self.model_switch_worker = worker
        worker.progress.connect(self._on_model_switch_progress)
        worker.switch_completed.connect(self._on_model_switch_completed)
        worker.switch_failed.connect(self._on_model_switch_failed)
        worker.finished.connect(self._on_model_switch_thread_finished)
        worker.start()

    def _on_model_switch_progress(self, message: str) -> None:
        self.model_badge.setText(message)
        self._set_status(message, "#f59e0b")

    def _finish_model_switch_ui(self, model_info=None, profile: str | None = None) -> None:
        self.prompt_input.setEnabled(True)
        self.send_btn.setEnabled(True)
        self.attach_btn.setEnabled(True)
        self.new_chat_btn.setEnabled(True)
        self.conv_list.setEnabled(True)
        try:
            self._refresh_model_badge(model_info, profile)
        except Exception:
            self.model_badge.setText("Modelo no disponible")
        self.prompt_input.setFocus()

    def _on_model_switch_completed(self, info) -> None:
        profile = getattr(self.service, "active_model_profile", "desconocido")
        self._finish_model_switch_ui(info, profile)
        self._set_status(f"Modo {profile.upper()} activo: {info.model_name}", "#22c55e")
        log_event = getattr(getattr(self.service, "memory", None), "log_tool_event", None)
        if self.current_conv_id and callable(log_event):
            log_event(
                self.current_conv_id,
                "cambio_modelo",
                "low",
                {"profile": profile, "model": info.model_name},
                True,
                f"Modelo cambiado al perfil {profile.upper()}: {info.model_name}",
                0,
            )
            self._refresh_activity_events(self.current_conv_id)
        QMessageBox.information(self, "Cambio de modelo completado", f"Modo {profile}: {info.model_name}")

    def _on_model_switch_failed(self, message: str) -> None:
        self._finish_model_switch_ui()
        self._set_status("No se pudo cambiar el modelo", "#D83B46")
        QMessageBox.critical(self, "No se pudo cambiar el modelo", message)

    def _on_model_switch_thread_finished(self) -> None:
        worker = self.model_switch_worker
        self.model_switch_worker = None
        if worker is not None:
            worker.deleteLater()

    def _start_generation(
        self, text: str, persist_user: bool = True, attachment_paths: list[str] | None = None,
        clipboard_images: list[tuple[str, QImage]] | None = None,
    ) -> None:
        if self.worker is not None or self.model_switch_worker is not None:
            return
        if self.current_conv_id is None:
            self.current_conv_id = self.service.create_conversation("Nueva conversación")
            self._load_conversations(selected_id=self.current_conv_id)
        if self.current_conv_id not in self._open_conversation_ids:
            self._open_conversation_ids.append(self.current_conv_id)
        normalized_command = text.strip().casefold()
        self._pending_standard_report_command = normalized_command if normalized_command in {"/status", "/speedtest"} else None
        self._pending_user_message = text
        attachment_paths = list(attachment_paths or [])
        self._pending_attachments = [
            dict(item) for item in self._pending_attachments
            if item.get("path") in attachment_paths or item.get("image") is not None
        ]
        self._streaming_buffer = ""
        if self._stream_ui_buffer is not None:
            self._stream_ui_buffer.clear()
        self._streaming_card = None
        self._set_busy(True, "Pensando...")
        self._follow_bottom = True
        self._render_conversation(self.current_conv_id, position_at_end=True)

        self.worker = AgentWorker(
            self.service, self.current_conv_id, text, persist_user=persist_user,
            attachment_paths=attachment_paths, clipboard_images=clipboard_images,
        )
        self.worker.event_received.connect(self._on_agent_event)
        self.worker.finished_turn.connect(self._on_worker_finished)
        self.worker.failed_turn.connect(self._on_worker_failed)
        self.worker.cancelled_turn.connect(self._on_worker_cancelled)
        self.worker.approval_needed.connect(self._on_approval_needed)
        self.worker.start()

    def _on_worker_failed(self, message: str) -> None:
        self._pending_standard_report_command = None
        if self._stream_ui_buffer is not None:
            self._stream_ui_buffer.clear()
        self._streaming_buffer = ""
        if self._active_chat_page is not None and self._active_chat_page.streaming_card is not None:
            card = self._active_chat_page.streaming_card
            self._active_chat_page.layout.removeWidget(card)
            card.hide()
            card.deleteLater()
            self._active_chat_page.streaming_card = None
            self._streaming_card = None
        if self._pending_user_message:
            self.prompt_input.setPlainText(self._pending_user_message)
        self._pending_user_message = None
        self.worker = None
        self._set_busy(False, "Error al leer adjuntos")
        if self.current_conv_id:
            self._render_conversation(self.current_conv_id)
        self._render_attachment_row()
        QMessageBox.warning(self, "No se pudo procesar el mensaje", message)
        self.prompt_input.setFocus()

    def _on_worker_cancelled(self) -> None:
        self._pending_standard_report_command = None
        if self._stream_ui_buffer is not None:
            self._stream_ui_buffer.clear()
        self._streaming_buffer = ""
        if self._pending_user_message:
            self.prompt_input.setPlainText(self._pending_user_message)
        self._pending_user_message = None
        if self._active_chat_page is not None and self._active_chat_page.streaming_card is not None:
            card = self._active_chat_page.streaming_card
            self._active_chat_page.layout.removeWidget(card)
            card.hide()
            card.deleteLater()
            self._active_chat_page.streaming_card = None
            self._streaming_card = None
        self.worker = None
        self._set_busy(False, "Detenida")
        if self.current_conv_id:
            self._render_conversation(self.current_conv_id)
        self._render_attachment_row()
        self.prompt_input.setFocus()

    def _regenerate_answer(self, assistant_message_id: int) -> None:
        if self.worker is not None or self.current_conv_id is None:
            return
        try:
            prompt = self.service.regenerate_last_answer(self.current_conv_id, assistant_message_id)
        except ValueError as exc:
            QMessageBox.information(self, "No se puede regenerar", str(exc))
            return
        self._pending_user_message = None
        self._start_generation(prompt, persist_user=False)

    def _edit_user_message(self, user_message_id: int) -> None:
        if self.worker is not None or not self.current_conv_id:
            return
        message = next(
            (m for m in self.service.get_messages(self.current_conv_id) if m.get("id") == user_message_id),
            None,
        )
        if message is None:
            return
        card = self._message_widgets.get(user_message_id)
        if card is None:
            return
        card.begin_inline_edit(
            message.get("content", ""),
            lambda edited, target=card, mid=user_message_id: self._save_inline_edit(target, mid, edited),
            card.end_inline_edit,
        )

    def _save_inline_edit(self, card: MessageCard, user_message_id: int, edited: str) -> None:
        edited = edited.strip()
        if not edited or self.worker is not None or not self.current_conv_id:
            return
        try:
            self.service.edit_user_message(self.current_conv_id, user_message_id, edited.strip())
        except ValueError as exc:
            QMessageBox.information(self, "No se puede editar", str(exc))
            return
        card.end_inline_edit()
        self._start_generation(edited.strip(), persist_user=False)

    def _stop_current_task(self) -> None:
        if self.worker is not None:
            self._set_status("Deteniendo...", "#f97316")
            self.stop_btn.setEnabled(False)
            self.worker.request_cancel()

    def _on_agent_event(self, ev: AgentEvent) -> None:
        if not self.current_conv_id:
            return
        if ev.kind == "status":
            msg = ev.message or ""
            if "Razonando" in msg or "Preparando" in msg:
                self._set_status(f"Pensando ({msg})..." if "paso" in msg else "Pensando...", "#f59e0b")
            else:
                self._set_status(msg, "#f59e0b")
        elif ev.kind == "token":
            self._set_status("Generando...", "#38bdf8")
            self._streaming_buffer += ev.message
            if self._stream_ui_buffer is not None:
                self._stream_ui_buffer.append(ev.message)
        elif ev.kind == "tool_start":
            if self._stream_ui_buffer is not None:
                self._stream_ui_buffer.flush()
                self._stream_ui_buffer.clear()
            self._streaming_buffer = ""
            page = self._active_chat_page
            if page is not None and page.streaming_card is not None:
                page.layout.removeWidget(page.streaming_card)
                page.streaming_card.hide()
                page.streaming_card.deleteLater()
                page.streaming_card = None
                self._streaming_card = None
            tool_name = (ev.data or {}).get("tool") or ""
            args_str = json.dumps((ev.data or {}).get("arguments", {}), ensure_ascii=False)
            item = QListWidgetItem(f"{ev.message}\n   {args_str}")
            item.setIcon(svg_icon("running"))
            self.actions_list.addItem(item)
            self.actions_list.scrollToBottom()
            self._set_status(
                f"Ejecutando herramienta: {tool_name}" if tool_name else "Ejecutando herramienta...",
                "#f59e0b",
            )
        elif ev.kind == "tool_result":
            data = ev.data or {}
            item = QListWidgetItem(
                f"[{str(data.get('risk', '')).upper()}] {data.get('tool')} ({data.get('elapsed_ms')} ms)\n"
                f"   {ev.message}"
            )
            item.setIcon(svg_icon("check" if data.get("ok") else "error"))
            self.actions_list.addItem(item)
            self.actions_list.scrollToBottom()
        elif ev.kind == "error":
            item = QListWidgetItem(f"Error: {ev.message}")
            item.setIcon(svg_icon("error", "#D83B46"))
            self.actions_list.addItem(item)
            self._set_status("Error", "#D83B46")

    def _on_worker_finished(self, _answer: str) -> None:
        if self._stream_ui_buffer is not None:
            self._stream_ui_buffer.flush()
            self._stream_ui_buffer.clear()
        self._pending_user_message = None
        report_command = self._pending_standard_report_command
        self._pending_standard_report_command = None
        self._streaming_buffer = ""
        self._streaming_card = None
        self._pending_attachments = []
        self._render_attachment_row()
        self.worker = None
        self._set_busy(False, "Listo")
        self._refresh_model_badge()
        if self.current_conv_id:
            if report_command:
                self._apply_standard_report(report_command, self.current_conv_id)
            convs = {c.id: c.title for c in self.service.list_conversations()}
            for i in range(self.conv_list.count()):
                item = self.conv_list.item(i)
                if item and item.data(Qt.ItemDataRole.UserRole) in convs:
                    item.setText(convs[item.data(Qt.ItemDataRole.UserRole)])
            self._render_conversation(self.current_conv_id)
            process_manager = getattr(self.service, "process_manager", None)
            if process_manager is not None and process_manager.is_scheduled_conversation(self.current_conv_id):
                self._sidebar_mode = "scheduled"
                self._load_scheduled_sidebar(selected_id=self.current_conv_id)
            else:
                self._refresh_active_sidebar(self.current_conv_id)
            if getattr(getattr(self.service.settings, "voice", None), "tts_enabled", False):
                try:
                    final_messages = self.service.get_messages(self.current_conv_id)
                    final_text = next((str(item.get("content", "")) for item in reversed(final_messages) if item.get("role") == "assistant"), _answer)
                except Exception:
                    final_text = _answer
                self._speak_response(final_text)
        else:
            self._speak_response(_answer)
        self.prompt_input.setFocus()

    def _apply_standard_report(self, command: str, conversation_id: str) -> None:
        """Replace free-form model prose with a stable report built from tool data."""
        try:
            messages = self.service.get_messages(conversation_id)
            tool_results = [
                (str(message.get("name", "")), _decode_tool_payload(message))
                for message in messages if message.get("role") == "tool"
            ]
            if command == "/speedtest":
                result = next((payload for name, payload in reversed(tool_results) if name == "run_internet_speed_test" and payload), None)
                report = _standard_speedtest_report(result)
            else:
                status = next((payload for name, payload in reversed(tool_results) if name == "get_system_status" and payload), None)
                speedtest = next((payload for name, payload in reversed(tool_results) if name == "run_internet_speed_test" and payload), None)
                data = status.get("data") if status and isinstance(status.get("data"), dict) else {}
                report = _standard_status_report(data, speedtest)
            last_assistant = next(
                (message for message in reversed(messages) if message.get("role") == "assistant" and message.get("id") is not None),
                None,
            )
            if last_assistant is not None:
                self.service.memory.replace_assistant_message(
                    conversation_id, int(last_assistant["id"]), report
                )
        except Exception as exc:  # noqa: BLE001 - keep the completed turn visible if normalization fails
            self.service.audit.log_event("standard_report_error", {"command": command, "error": str(exc)})

    def _on_approval_needed(
        self, req: ApprovalRequest, done_event: threading.Event, holder: dict[str, bool]
    ) -> None:
        preferences = self.service.settings.notifications
        if preferences.enabled and preferences.authorization_required and self.tray_icon is not None:
            self._pending_notification_conversation = self.current_conv_id
            self.tray_icon.showMessage(
                "Autorización requerida",
                f"{self.assistant_name} necesita autorización para {req.tool_name}.",
                QSystemTrayIcon.MessageIcon.Warning,
                10000,
            )
            self._restore_from_tray()
        self._set_status("Esperando autorización...", "#D83B46")
        args_pretty = json.dumps(req.arguments, indent=2, ensure_ascii=False)
        msg = QMessageBox(self)
        msg.setWindowTitle(f"Autorización requerida — {self.assistant_name}")
        msg.setIcon(
            QMessageBox.Icon.Warning
            if req.risk.value == "high"
            else QMessageBox.Icon.Question
        )
        msg.setText(
            f"{self.assistant_name} solicita permiso para una acción de riesgo {req.risk.value.upper()}:\n\n"
            f"Herramienta: {req.tool_name}\n"
            f"Motivo: {req.reason}"
        )
        msg.setDetailedText(args_pretty)
        allow_btn = msg.addButton("Autorizar", QMessageBox.ButtonRole.AcceptRole)
        msg.addButton("Denegar", QMessageBox.ButtonRole.RejectRole)
        msg.exec()
        holder["approved"] = msg.clickedButton() == allow_btn
        done_event.set()
        self._set_status("Ejecutando herramienta...", "#f59e0b")

    def _open_settings(self) -> None:
        if self.worker is not None or self.model_switch_worker is not None:
            QMessageBox.information(self, "Tarea en curso", "Detén la tarea actual antes de cambiar ajustes.")
            return
        dlg = SettingsDialog(self.service.settings, self.service.memory, self)
        if dlg.exec():
            updated = dlg.build_updated_settings()
            self.service.update_settings(updated)
            self._close_to_tray = bool(updated.ui.close_to_tray)
            self.voice_btn.setVisible(bool(updated.voice.enabled))
            self._install_shortcuts()
            for page in self._chat_pages.values():
                self._update_welcome_shortcuts(page)
            self._refresh_model_badge()
            QMessageBox.information(self, "Configuración guardada", "Los cambios se guardaron en config.yaml.")
        self.prompt_input.setFocus()

    def _setup_system_tray(self) -> None:
        if not self._tray_enabled:
            return
        self.tray_icon = QSystemTrayIcon(self.windowIcon(), self)
        self.tray_icon.setToolTip("Salacio")
        menu = QMenu(self)
        open_action = menu.addAction("Abrir Salacio")
        settings_action = menu.addAction("Configuración")
        activity_action = menu.addAction("Ver procesos o actividad")
        menu.addSeparator()
        quit_action = menu.addAction("Cerrar Salacio")
        open_action.triggered.connect(self._restore_from_tray)
        settings_action.triggered.connect(self._open_settings_from_tray)
        activity_action.triggered.connect(self._show_activity_from_tray)
        quit_action.triggered.connect(self._quit_from_tray)
        self.tray_icon.setContextMenu(menu)
        self.tray_icon.activated.connect(self._on_tray_activated)
        self.tray_icon.messageClicked.connect(self._open_notification_result)
        self.tray_icon.show()

    def _notify_process_finished(self, process: dict[str, Any]) -> None:
        preferences = self.service.settings.notifications
        if not preferences.enabled:
            return
        failed = process.get("status") == "failed"
        if failed and not preferences.errors:
            return
        if not failed and process.get("automation") and not preferences.automation_complete:
            return
        if not failed and not process.get("automation") and not preferences.process_complete:
            return
        self._pending_notification_conversation = process.get("conversation_id")
        title = (
            "Salacio encontró un error" if failed
            else "Salacio terminó una automatización" if process.get("automation")
            else "Salacio terminó un proceso"
        )
        body = f"{process.get('label', 'Tarea')}: {'falló' if failed else 'el resultado está listo'}. Pulsa para abrirlo."
        icon = QSystemTrayIcon.MessageIcon.Warning if failed else QSystemTrayIcon.MessageIcon.Information
        # Always surface completion in the app; Windows may have no usable tray
        # (or may suppress toast notifications), so the tray cannot be required.
        self.statusBar().showMessage(f"{title}: {body}", 15000)
        if self.tray_icon is not None:
            self.tray_icon.showMessage(title, body[:240], icon, 10000)

    def _open_notification_result(self) -> None:
        conversation_id = self._pending_notification_conversation
        self._pending_notification_conversation = None
        self._restore_from_tray()
        if conversation_id:
            self._load_conversations(conversation_id)
            self._jump_to_bottom(conversation_id)

    def _restore_from_tray(self) -> None:
        if self.isMinimized():
            if self.windowState() & Qt.WindowState.WindowMaximized:
                self.showMaximized()
            else:
                self.showNormal()
        else:
            self.show()
        self.raise_()
        self.activateWindow()

    def _open_settings_from_tray(self) -> None:
        self._restore_from_tray()
        self._open_settings()

    def _show_activity_from_tray(self) -> None:
        self._restore_from_tray()
        if not self.toggle_activity_btn.isChecked():
            self.toggle_activity_btn.setChecked(True)
        self._show_process_center()

    def _show_process_center(self) -> None:
        dialog = TaskCenterDialog(self.service, self)
        dialog.exec()

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in {
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        }:
            self._restore_from_tray()

    def _quit_from_tray(self) -> None:
        self._quit_requested = True
        if self.tray_icon is not None:
            self.tray_icon.hide()
        self.close()

    def closeEvent(self, event) -> None:  # noqa: N802
        if self._tray_enabled and not self._quit_requested:
            if self._close_to_tray:
                event.ignore()
                self.hide()
                return
        self._store_active_page_state()
        self._ui_settings.sync()
        app_inst = QApplication.instance()
        if app_inst is not None:
            app_inst.removeEventFilter(self)
        self._save_ui_state()
        if self.current_conv_id and not self.service.get_messages(self.current_conv_id):
            delete_conversation = getattr(self.service, "delete_conversation", None)
            if callable(delete_conversation):
                delete_conversation(self.current_conv_id)
        if self.worker is not None:
            self.worker.request_cancel()
            self.worker.wait(2000)
        if self.model_switch_worker is not None:
            self.model_switch_worker.wait()
        if self._voice_recorder is not None:
            self._voice_recorder.stop()
        if self._speech_output is not None:
            self._speech_output.stop()
            self._speech_output.setSource(QUrl())
        for thread in (self._voice_worker, self._speech_worker):
            if thread is not None and thread.isRunning():
                thread.wait(5000)
        from app.core.voice import release_cached_models
        release_cached_models()
        self.service.shutdown()
        super().closeEvent(event)
        if (self._quit_requested or not self._close_to_tray) and app_inst is not None:
            app_inst.quit()


JarvisMainWindow = SalacioMainWindow


def _set_windows_app_user_model_id() -> None:
    """Give the Windows taskbar a stable Salacio identity instead of pythonw.exe."""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        set_app_id = ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID
        set_app_id.argtypes = [ctypes.c_wchar_p]
        set_app_id.restype = ctypes.c_long
        result = set_app_id("Salacio.Desktop")
        if result < 0:
            raise OSError(result, "No se pudo registrar el identificador de Salacio en Windows.")
    except (AttributeError, OSError):
        # The window and shortcut still carry the icon if shell identity is unavailable.
        return


def run_desktop_app(config_path: str | None = None) -> int:
    from .single_instance import SingleInstanceGuard

    _set_windows_app_user_model_id()
    app = QApplication(sys.argv)
    app.setApplicationName("Salacio")
    app.setApplicationDisplayName("Salacio")
    app.setWindowIcon(application_icon())
    app.setQuitOnLastWindowClosed(not QSystemTrayIcon.isSystemTrayAvailable())
    instance_guard = SingleInstanceGuard()
    if not instance_guard.start_or_activate():
        return 0
    app.aboutToQuit.connect(instance_guard.close)
    service = SalacioService(config_path=config_path)
    window = SalacioMainWindow(service, tray_enabled=True)
    instance_guard.activate_requested.connect(window._restore_from_tray)
    window.show()
    return app.exec()
