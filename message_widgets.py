"""Visual message and streaming widgets for the desktop interface."""

from __future__ import annotations

import hashlib
import html
import math
import re
from pathlib import Path
from typing import Any

from PyQt6.QtCore import (
    QByteArray, QBuffer, QIODevice, QObject, QRegularExpression, QSize, Qt,
    QTimer, QUrl, pyqtSignal,
)
from PyQt6.QtGui import (
    QColor, QCursor, QImage, QImageReader, QPainter, QPainterPath, QPixmap,
    QSyntaxHighlighter, QTextCharFormat, QTextDocument,
)
from PyQt6.QtWidgets import (
    QApplication, QDialog, QFrame, QHBoxLayout, QLabel, QPushButton,
    QSizePolicy, QTextBrowser, QTextEdit, QVBoxLayout, QWidget,
)

from app.core.attachments import MAX_IMAGE_BYTES, MAX_IMAGE_DIMENSION, MAX_IMAGE_PIXELS
from .icons import icon as svg_icon


def _format_markdown_html(text: str, preserve_newlines: bool = False) -> str:
    """Renderiza Markdown completo a HTML limpio compatible con QTextBrowser."""
    source = text or ""

    def render_text(fragment: str) -> str:
        if not fragment:
            return ""
        if preserve_newlines:
            fragment = re.sub(r"(?<!\n)\n(?!\n)", "  \n", fragment)
        doc = QTextDocument()
        doc.setMarkdown(fragment)
        raw_html = doc.toHtml()
        match = re.search(r"<body[^>]*>(.*)</body>", raw_html, flags=re.DOTALL | re.IGNORECASE)
        body = match.group(1).strip() if match else raw_html
        body = re.sub(r"<code([^>]*)>", r"<code\1 style='font-family:Consolas,monospace;background:#1C1D25;color:#E7E8EE;'>", body)
        body = re.sub(r"<a ", r"<a style='color:#E56A73;text-decoration:underline;' ", body)
        body = re.sub(r"<h([1-4])([^>]*)>", r"<h\1\2 style='color:#F0F0F4;margin:14px 0 6px 0;'>", body)
        return body

    parts: list[str] = []
    cursor = 0
    fence = re.compile(r"^ {0,3}```([^\r\n`]*)\r?\n(.*?)(?:^ {0,3}```\s*$|\Z)", re.MULTILINE | re.DOTALL)
    for match in fence.finditer(source):
        parts.append(render_text(source[cursor:match.start()]))
        language = match.group(1).strip()
        code = match.group(2)
        lang_attr = f" data-language='{html.escape(language, quote=True)}'" if language else ""
        language_label = (
            f"<span style='color:#A8AAB6;font-size:10px;'>{html.escape(language)}</span><br>"
            if language
            else ""
        )
        parts.append(
            "<pre" + lang_attr + " style='background:#111218;border:1px solid rgba(255,255,255,.08);"
            "padding:12px;margin:9px 0;font-family:Consolas,monospace;font-size:12px;"
            "color:#E7E8EE;white-space:pre-wrap;border-radius:8px;'>"
            + language_label
            + "<code>"
            + html.escape(code, quote=False)
            + "</code></pre>"
        )
        cursor = match.end()
    parts.append(render_text(source[cursor:]))
    return "".join(parts)

def _read_scaled_image(*, path: Path | None = None, data: bytes | None = None,
                       bounds: QSize = QSize(900, 650)) -> tuple[QImage | None, QSize]:
    """Decode only a bounded preview; reject oversized or malformed images first."""
    buffer = None
    if data is not None:
        if not data or len(data) > MAX_IMAGE_BYTES:
            return None, QSize()
        buffer = QBuffer()
        buffer.setData(QByteArray(data))
        if not buffer.open(QIODevice.OpenModeFlag.ReadOnly):
            return None, QSize()
        reader = QImageReader(buffer)
    elif path is not None:
        try:
            if not path.is_file() or path.stat().st_size > MAX_IMAGE_BYTES:
                return None, QSize()
        except OSError:
            return None, QSize()
        reader = QImageReader(str(path))
    else:
        return None, QSize()
    reader.setAutoTransform(True)
    source_size = reader.size()
    if (not source_size.isValid() or source_size.width() > MAX_IMAGE_DIMENSION
            or source_size.height() > MAX_IMAGE_DIMENSION
            or source_size.width() * source_size.height() > MAX_IMAGE_PIXELS):
        if buffer is not None:
            buffer.close()
        return None, source_size
    reader.setScaledSize(source_size.scaled(bounds, Qt.AspectRatioMode.KeepAspectRatio))
    image = reader.read()
    if buffer is not None:
        buffer.close()
    if image.isNull():
        return None, source_size
    return image, source_size

class StreamingBuffer(QObject):
    """Coalesces token updates, while allowing explicit final/cancel flushes."""

    def __init__(self, on_flush, interval_ms: int = 30, threshold: int = 96, parent=None) -> None:
        super().__init__(parent)
        self.on_flush = on_flush
        self.threshold = threshold
        self.text = ""
        self.pending = ""
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.setInterval(interval_ms)
        self.timer.timeout.connect(self.flush)

    def append(self, text: str) -> None:
        if not text:
            return
        self.text += text
        self.pending += text
        if len(self.pending) >= self.threshold or "\n" in text:
            self.flush()
        elif not self.timer.isActive():
            self.timer.start()

    def flush(self) -> None:
        self.timer.stop()
        if self.text:
            self.on_flush(self.text)
            self.pending = ""

    def clear(self) -> None:
        self.timer.stop()
        self.text = ""
        self.pending = ""


class RichTextBlock(QTextBrowser):
    def __init__(self, text: str = "", parent=None) -> None:
        super().__init__(parent)
        self.setOpenExternalLinks(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setSizeAdjustPolicy(QTextBrowser.SizeAdjustPolicy.AdjustToContents)
        self.setStyleSheet("background:transparent;border:0;padding:0;")
        self.document().documentLayout().documentSizeChanged.connect(self._fit_height)
        self.setHtml(text)
        self._fit_height()

    def set_markdown(self, text: str, preserve_newlines: bool = False) -> None:
        """Render Markdown and inline validated local image files as chat media."""
        pattern = re.compile(r"!\[([^\]]*)\]\(([^)\r\n]+)\)")
        resources: list[tuple[QUrl, QImage]] = []

        def inline_image(match: re.Match[str]) -> str:
            reference = match.group(2).strip().strip("<>")
            url = QUrl(reference)
            path = Path(url.toLocalFile()) if url.isLocalFile() else Path(reference)
            try:
                image, _source_size = _read_scaled_image(path=path)
                if image is None:
                    return match.group(0)
                image_key = hashlib.sha1(str(path.resolve()).encode("utf-8")).hexdigest()
                resource = QUrl(f"salacio-image://{image_key}")
                resources.append((resource, image))
                return f"![{match.group(1)}]({resource.toString()})"
            except (OSError, ValueError, RuntimeError, MemoryError):
                return match.group(0)

        markdown = pattern.sub(inline_image, text or "")
        self.setHtml(_format_markdown_html(markdown, preserve_newlines=preserve_newlines))
        for resource, image in resources:
            self.document().addResource(QTextDocument.ResourceType.ImageResource, resource, image)
        if resources:
            self.document().markContentsDirty(0, self.document().characterCount())

    def _fit_height(self, *_args) -> None:
        self.setFixedHeight(max(26, math.ceil(self.document().size().height()) + 8))


class ClickableImage(QLabel):
    clicked = pyqtSignal()

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mousePressEvent(event)


class ImageViewer(QDialog):
    """Visor sencillo que vuelve a escalar la imagen al cambiar el tamaño."""

    def __init__(self, pixmap: QPixmap, parent=None) -> None:
        super().__init__(parent)
        self._source = pixmap
        self.setWindowTitle("Vista previa")
        self.resize(min(max(pixmap.width(), 480), 1100), min(max(pixmap.height(), 360), 800))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        self.image = QLabel()
        self.image.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.image.setMinimumSize(160, 120)
        layout.addWidget(self.image)
        self._scale_image()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._scale_image()

    def _scale_image(self) -> None:
        self.image.setPixmap(self._source.scaled(
            self.image.size(), Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        ))


def _rounded_pixmap(source: QPixmap, size: QSize, radius: float = 10) -> QPixmap:
    scaled = source.scaled(size, Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                           Qt.TransformationMode.SmoothTransformation)
    x = max(0, (scaled.width() - size.width()) // 2)
    y = max(0, (scaled.height() - size.height()) // 2)
    cropped = scaled.copy(x, y, size.width(), size.height())
    result = QPixmap(size)
    result.fill(Qt.GlobalColor.transparent)
    painter = QPainter(result)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    path = QPainterPath()
    path.addRoundedRect(0, 0, size.width(), size.height(), radius, radius)
    painter.setClipPath(path)
    painter.drawPixmap(0, 0, cropped)
    painter.end()
    return result


class CodeSyntaxHighlighter(QSyntaxHighlighter):
    """Lightweight built-in syntax coloring for common fenced-code languages."""

    _KEYWORDS = {
        "python": "and as assert async await break class continue def del elif else except False finally for from global if import in is lambda None nonlocal not or pass raise return True try while with yield",
        "javascript": "async await break case catch class const continue debugger default delete do else export extends false finally for from function if import in instanceof let new null return static super switch this throw true try typeof var void while with yield",
        "typescript": "abstract any as async await boolean break case catch class const continue debugger default delete do else enum export extends false finally for from function if implements import in instanceof interface let new null number private protected public return static super switch this throw true try type typeof var void while with yield",
        "json": "false null true",
        "java": "abstract boolean break byte case catch char class const continue default do double else enum extends final finally float for if implements import instanceof int interface long native new package private protected public return short static strictfp super switch synchronized this throw throws transient try void volatile while",
        "c": "auto break case char const continue default do double else enum extern float for goto if int long register return short signed sizeof static struct switch typedef union unsigned void volatile while",
        "cpp": "alignas auto bool break case catch char class const constexpr continue default delete do double else enum explicit extern false float for friend if inline int long namespace new nullptr operator private protected public return short signed sizeof static struct switch template this throw true try typedef typename union unsigned using virtual void volatile while",
    }

    def __init__(self, document, language: str) -> None:
        super().__init__(document)
        self.language = language.lower().split()[0] if language else ""
        self._keyword_format = QTextCharFormat()
        self._keyword_format.setForeground(QColor("#c4b5fd"))
        self._keyword_format.setFontWeight(700)
        self._string_format = QTextCharFormat()
        self._string_format.setForeground(QColor("#86efac"))
        self._number_format = QTextCharFormat()
        self._number_format.setForeground(QColor("#fbbf24"))
        self._comment_format = QTextCharFormat()
        self._comment_format.setForeground(QColor("#94a3b8"))
        self._comment_format.setFontItalic(True)

    def set_language(self, language: str) -> None:
        normalized = language.lower().split()[0] if language else ""
        if normalized != self.language:
            self.language = normalized
            self.rehighlight()

    def highlightBlock(self, text: str) -> None:  # noqa: N802
        keywords = self._KEYWORDS.get(self.language)
        if self.language in ("js", "jsx", "mjs", "cjs"):
            keywords = self._KEYWORDS["javascript"]
        elif self.language in ("ts", "tsx"):
            keywords = self._KEYWORDS["typescript"]
        elif self.language in ("cc", "cxx", "hpp", "h", "hh"):
            keywords = self._KEYWORDS["cpp"]
        elif self.language in ("py", "pyw"):
            keywords = self._KEYWORDS["python"]
        if keywords:
            for keyword in keywords.split():
                expression = QRegularExpression(rf"\b{re.escape(keyword)}\b")
                match = expression.globalMatch(text)
                while match.hasNext():
                    item = match.next()
                    self.setFormat(item.capturedStart(), item.capturedLength(), self._keyword_format)
        for pattern in (r"\"(?:\\.|[^\"\\])*\"", r"'(?:\\.|[^'\\])*'", r"`(?:\\.|[^`\\])*`"):
            match = QRegularExpression(pattern).globalMatch(text)
            while match.hasNext():
                item = match.next()
                self.setFormat(item.capturedStart(), item.capturedLength(), self._string_format)
        match = QRegularExpression(r"\b\d+(?:\.\d+)?\b").globalMatch(text)
        while match.hasNext():
            item = match.next()
            self.setFormat(item.capturedStart(), item.capturedLength(), self._number_format)
        comment_pattern = r"#.*$" if self.language in ("py", "python", "pyw", "sh", "bash", "yaml", "yml") else r"//.*$|/\*.*?\*/"
        match = QRegularExpression(comment_pattern).globalMatch(text)
        while match.hasNext():
            item = match.next()
            self.setFormat(item.capturedStart(), item.capturedLength(), self._comment_format)


class MessageCard(QFrame):
    """A message card whose controls are real widgets outside its rich text."""

    def __init__(self, speaker: str, text: str, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("MessageCard")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setProperty("messageRole", "user" if speaker == "Tú" else "assistant")
        self._apply_role_style(speaker == "Tú")
        self.setMaximumWidth(720 if speaker == "Tú" else 1040)
        self.raw_text = text
        self._body_segments: list[tuple[str, QWidget]] = []
        self.body_layout = QVBoxLayout()
        self.body_layout.setContentsMargins(0, 0, 0, 0)
        self.body_layout.setSpacing(4)
        self.root_layout = QVBoxLayout(self)
        self.root_layout.setContentsMargins(12, 10, 12, 8)
        self.root_layout.setSpacing(6)
        self.header = QLabel(speaker)
        self.header.setObjectName("MessageSpeaker")
        self.header.setStyleSheet("background-color: transparent;")
        self.root_layout.addWidget(self.header)
        self.root_layout.addLayout(self.body_layout)
        self.attachments_widget = QWidget(self)
        self.attachments_widget.setObjectName("MessageAttachments")
        self.attachments_layout = QHBoxLayout(self.attachments_widget)
        self.attachments_layout.setContentsMargins(0, 3, 0, 0)
        self.attachments_layout.setSpacing(8)
        self.attachments_layout.addStretch(1)
        self.attachments_widget.hide()
        self.root_layout.addWidget(self.attachments_widget)
        self.actions_layout = QHBoxLayout()
        if speaker == "Tú":
            self.actions_layout.addStretch(1)
        self.copy_button = QPushButton("Copiar")
        self.copy_button.setObjectName("MessageActionBtn")
        self.copy_button.setProperty("messageRole", self.property("messageRole"))
        self._style_message_button(self.copy_button)
        self.copy_button.setIcon(svg_icon("copy"))
        self.copy_button.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.copy_button.setFixedWidth(self._action_button_width(self.copy_button))
        self.copy_button.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.copy_button.clicked.connect(self._copy_message)
        self.actions_layout.addWidget(self.copy_button)
        if speaker != "Tú":
            self.actions_layout.addStretch(1)
        self.root_layout.addLayout(self.actions_layout)
        self._fade_animation: QPropertyAnimation | None = None

    def set_message(self, speaker: str, text: str) -> None:
        self.header.setText(speaker)
        self.setProperty("messageRole", "user" if speaker == "Tú" else "assistant")
        self._apply_role_style(speaker == "Tú")
        self.raw_text = text
        self.set_streaming_text(text)

    def _apply_role_style(self, is_user: bool) -> None:
        color = "#351820" if is_user else "#20222B"
        role = "user" if is_user else "assistant"
        self.setStyleSheet(
            f"QFrame#MessageCard {{ background-color: {color}; border: 0; border-radius: 12px; }}"
        )
        for button in self.findChildren(QPushButton):
            button.setProperty("messageRole", role)
            button.style().unpolish(button)
            button.style().polish(button)
        self.update()

    def add_markdown(self, text: str) -> None:
        self.set_streaming_text(text)

    def set_attachments(self, attachments: list[dict[str, Any]]) -> None:
        while self.attachments_layout.count() > 1:
            item = self.attachments_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        if not attachments:
            self.attachments_widget.hide()
            return
        for attachment in attachments:
            pixmap = attachment.get("preview_pixmap")
            if isinstance(pixmap, QPixmap) and not pixmap.isNull():
                thumb = ClickableImage(self.attachments_widget)
                thumb.setObjectName("MessageImageThumbnail")
                thumb.setFixedSize(148, 104)
                thumb.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
                thumb.setPixmap(_rounded_pixmap(pixmap, thumb.size()))
                thumb.setToolTip(f"Abrir {attachment.get('name', 'imagen')}")
                thumb.clicked.connect(lambda image=pixmap: ImageViewer(image, self).exec())
                self.attachments_layout.insertWidget(self.attachments_layout.count() - 1, thumb)
                continue
            size = int(attachment.get("size_bytes", 0))
            if size < 1024 * 1024:
                size_label = f"{size / 1024:.1f} KiB"
            else:
                size_label = f"{size / (1024 * 1024):.1f} MiB"
            label = QLabel(
                f"{attachment.get('name', 'archivo')} ({attachment.get('width', '?')}×{attachment.get('height', '?')} px, {size_label})"
                if attachment.get("kind") == "image" else
                f"{attachment.get('name', 'archivo')} ({attachment.get('extension', '')}, {size_label})"
            )
            label.setObjectName("MessageAttachmentsLabel")
            self.attachments_layout.insertWidget(self.attachments_layout.count() - 1, label)
        self.attachments_widget.show()

    def begin_inline_edit(self, text: str, save_callback, cancel_callback) -> None:
        if getattr(self, "_inline_editor", None) is not None:
            return
        for _kind, widget in self._body_segments:
            widget.hide()
        self._edit_action_widgets = []
        for index in range(self.actions_layout.count()):
            widget = self.actions_layout.itemAt(index).widget()
            if widget is not None:
                widget.hide()
                self._edit_action_widgets.append(widget)
        editor = QWidget(self)
        layout = QVBoxLayout(editor)
        layout.setContentsMargins(0, 4, 0, 0)
        self._inline_editor = QTextEdit(editor)
        self._inline_editor.setObjectName("InlineMessageEditor")
        self._inline_editor.setPlainText(text)
        is_user = self.property("messageRole") == "user"
        editor_bg = "#2B171D" if is_user else "#191B24"
        editor_border = "#50303A" if is_user else "#343640"
        self._inline_editor.setStyleSheet(
            f"QTextEdit#InlineMessageEditor {{ background-color: {editor_bg}; "
            f"border: 1px solid {editor_border}; border-radius: 8px; padding: 3px; }}"
        )
        self._inline_editor.document().setDocumentMargin(2)
        font_metrics = self._inline_editor.fontMetrics()
        viewport_width = self.parentWidget().width() if self.parentWidget() else self.width()
        max_editor_width = max(1, min(900, viewport_width - 40))
        editor_width = min(max_editor_width, max(360, self.width()))
        self._inline_original_widths = (self.minimumWidth(), self.maximumWidth())
        self.setMinimumWidth(editor_width + 24)
        self.setMaximumWidth(editor_width + 24)
        editor.setMinimumWidth(editor_width)
        editor.setMaximumWidth(editor_width)
        editor.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._inline_editor.document().setTextWidth(editor_width - 16)
        text_height = self._inline_editor.document().size().height()
        self._inline_editor.setFixedSize(editor_width, max(100, min(320, math.ceil(text_height + 40))))
        layout.addWidget(self._inline_editor)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        cancel = QPushButton("Cancelar")
        cancel.setMinimumHeight(38)
        cancel.setMinimumWidth(104)
        cancel.setProperty("messageRole", self.property("messageRole"))
        self._style_message_button(cancel)
        cancel.clicked.connect(lambda: cancel_callback())
        send = QPushButton("Guardar y enviar")
        send.setMinimumHeight(38)
        send.setMinimumWidth(148)
        send.setObjectName("PrimaryBtn")
        send.setIcon(svg_icon("send", "#FFFFFF"))
        send.clicked.connect(lambda: save_callback(self._inline_editor.toPlainText()))
        buttons.addWidget(cancel)
        buttons.addWidget(send)
        layout.addLayout(buttons)
        self.root_layout.insertWidget(2, editor)
        self._inline_editor_shell = editor
        self._inline_original_text = text

    def end_inline_edit(self) -> str:
        editor = getattr(self, "_inline_editor", None)
        if editor is None:
            return ""
        text = editor.toPlainText()
        self.root_layout.removeWidget(self._inline_editor_shell)
        self._inline_editor_shell.deleteLater()
        self._inline_editor = None
        self._inline_editor_shell = None
        minimum, maximum = getattr(self, "_inline_original_widths", (0, 16777215))
        self.setMinimumWidth(minimum)
        self.setMaximumWidth(maximum)
        self._inline_original_widths = None
        for _kind, widget in self._body_segments:
            widget.show()
        for widget in getattr(self, "_edit_action_widgets", []):
            widget.show()
        self._edit_action_widgets = []
        return text

    def _copy_message(self) -> None:
        QApplication.clipboard().setText(self.raw_text)

    def _code_segment(self, language: str, code: str) -> QWidget:
        code_shell = QWidget()
        code_layout = QVBoxLayout(code_shell)
        code_layout.setContentsMargins(0, 0, 0, 0)
        language_label = QLabel(language)
        language_label.setTextFormat(Qt.TextFormat.PlainText)
        language_label.setStyleSheet("color:#A8AAB6;font-size:10px;")
        code_layout.addWidget(language_label)
        code_view = RichTextBlock()
        code_layout.addWidget(code_view)
        highlighter = CodeSyntaxHighlighter(code_view.document(), language)
        copy_code = QPushButton("Copiar")
        copy_code.setObjectName("CodeCopyBtn")
        copy_code.setIcon(svg_icon("copy"))
        copy_code.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        copy_code.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        copy_code.clicked.connect(
            lambda _checked=False, button=copy_code: QApplication.clipboard().setText(
                button.property("copyText") or ""
            )
        )
        code_layout.addWidget(copy_code, alignment=Qt.AlignmentFlag.AlignRight)
        code_shell.code_view = code_view
        code_shell.language_label = language_label
        code_shell.highlighter = highlighter
        copy_code.setProperty("language", language)
        copy_code.setProperty("copyText", code)
        return code_shell

    @staticmethod
    def _set_code_html(view: RichTextBlock, code: str) -> None:
        view.setHtml(
            "<pre style='background:#111218;border:1px solid rgba(255,255,255,.08);padding:12px;margin:0;"
            "font-family:Consolas,monospace;font-size:12px;color:#E7E8EE;white-space:pre-wrap;border-radius:8px;'><code>"
            + html.escape(code, quote=False)
            + "</code></pre>"
        )

    def set_streaming_text(self, text: str) -> None:
        self.raw_text = text
        fence = re.compile(r"^ {0,3}```([^\r\n`]*)\r?\n(.*?)(?:^ {0,3}```\s*$|\Z)", re.MULTILINE | re.DOTALL)
        descriptors: list[tuple[str, str, str]] = []
        cursor = 0
        for match in fence.finditer(text):
            descriptors.append(("markdown", text[cursor:match.start()], ""))
            descriptors.append(("code", match.group(2), match.group(1).strip()))
            cursor = match.end()
        descriptors.append(("markdown", text[cursor:], ""))

        for index, (kind, value, language) in enumerate(descriptors):
            if index >= len(self._body_segments) or self._body_segments[index][0] != kind:
                if index < len(self._body_segments):
                    old_kind, old_widget = self._body_segments[index]
                    self.body_layout.removeWidget(old_widget)
                    old_widget.deleteLater()
                    self._body_segments.pop(index)
                widget = RichTextBlock() if kind == "markdown" else self._code_segment(language, value)
                self._body_segments.insert(index, (kind, widget))
                self.body_layout.insertWidget(index, widget)
            widget = self._body_segments[index][1]
            if kind == "markdown":
                widget.set_markdown(value, preserve_newlines=self.property("messageRole") == "user")
            else:
                widget.language_label.setText(language)
                widget.highlighter.set_language(language)
                self._set_code_html(widget.code_view, value)
                widget.findChild(QPushButton, "CodeCopyBtn").setProperty("copyText", value)

        while len(self._body_segments) > len(descriptors):
            _, widget = self._body_segments.pop()
            self.body_layout.removeWidget(widget)
            widget.deleteLater()

    def add_action(self, text: str, callback, object_name: str) -> QPushButton:
        button = QPushButton(text)
        button.setObjectName(object_name)
        button.setProperty("messageRole", self.property("messageRole"))
        self._style_message_button(button)
        button.setIcon(svg_icon("edit" if object_name == "MessageEditBtn" else "activity"))
        button.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        button.setFixedWidth(self._action_button_width(button))
        button.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        button.clicked.connect(callback)
        self.actions_layout.insertWidget(max(0, self.actions_layout.count() - 1), button)
        return button

    @staticmethod
    def _action_button_width(button: QPushButton) -> int:
        # QSS padding is applied after construction; leave a small margin over
        # Qt's natural hint so text and icons never clip without stretching.
        return button.sizeHint().width() + 32

    def _style_message_button(self, button: QPushButton) -> None:
        is_user = self.property("messageRole") == "user"
        background, border, hover = (
            ("#2B171D", "#50303A", "#3A2028") if is_user
            else ("#191B24", "#343640", "#252832")
        )
        button.setStyleSheet(
            f"QPushButton {{ background-color: {background}; border: 1px solid {border}; "
            f"border-radius: 8px; color: #E7E8EE; }} "
            f"QPushButton:hover {{ background-color: {hover}; }}"
        )

