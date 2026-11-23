"""Set the interval for an external audio track on the source timeline."""

from pathlib import Path
from subprocess import TimeoutExpired

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QLabel, QPushButton,
    QComboBox, QHBoxLayout, QVBoxLayout,
)

from ai_shorts_studio.media.redub import MAX_VOICE_ROUNDING_US, RedubPlan, probe_voice
from ai_shorts_studio.ui.timecode_edit import TimecodeEdit, format_timecode


class RedubDialog(QDialog):
    def __init__(self, metadata, parent=None, *, plan=None):
        super().__init__(parent)
        self.setWindowTitle('Переозвучка видео')
        self.resize(560, 300)
        self.duration_us = metadata['duration_us']
        self.audio_path = None
        self.voice_duration_us = None
        self.plan = None
        self.action = None
        self.custom_end = False

        layout = QVBoxLayout(self)
        help_text = QLabel('Новая дорожка звучит в указанном диапазоне. За его пределами используется выбранный исходный звук или тишина.')
        help_text.setWordWrap(True)
        layout.addWidget(help_text)
        form = QFormLayout()
        layout.addLayout(form)

        audio = QHBoxLayout()
        self.audio_name = QLabel('Файл не выбран')
        self.audio_name.setTextFormat(Qt.TextFormat.PlainText)
        self.audio_name.setWordWrap(True)
        browse = QPushButton('Выбрать файл…')
        browse.clicked.connect(self.choose_audio)
        audio.addWidget(self.audio_name, 1)
        audio.addWidget(browse)
        form.addRow('Новая озвучка', audio)

        self.start = TimecodeEdit()
        self.start.editingFinished.connect(self.update_default_end)
        self.end = TimecodeEdit()
        self.end.set_us(self.duration_us)
        self.end.textEdited.connect(self.end_edited)
        self.end.editingFinished.connect(self.update_actions)
        form.addRow('Начало замены', self.start)
        form.addRow('Конец замены', self.end)

        self.original = QComboBox()
        for track in metadata['audio']:
            self.original.addItem(f"{track['title']} · #{track['index']}", track['index'])
        self.original.addItem('Тишина', None)
        form.addRow('Звук вне замены', self.original)

        self.error = QLabel()
        self.error.setTextFormat(Qt.TextFormat.PlainText)
        self.error.setWordWrap(True)
        self.error.setStyleSheet('color:#ffb4a8')
        layout.addWidget(self.error)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText('Закрыть')
        buttons.rejected.connect(self.reject)
        self.preview_start = buttons.addButton('Предпросмотр начала', QDialogButtonBox.ButtonRole.ActionRole)
        self.preview_end = buttons.addButton('Предпросмотр стыка', QDialogButtonBox.ButtonRole.ActionRole)
        self.export = buttons.addButton('Сохранить MP4…', QDialogButtonBox.ButtonRole.ActionRole)
        self.preview_start.clicked.connect(lambda: self.finish('preview_start'))
        self.preview_end.clicked.connect(lambda: self.finish('preview_end'))
        self.export.clicked.connect(lambda: self.finish('export'))
        layout.addWidget(buttons)

        if plan is not None:
            self.start.set_us(plan.start_us)
            self.end.set_us(plan.end_us)
            index = self.original.findData(plan.original_audio_index)
            self.original.setCurrentIndex(max(0, index))
            self.custom_end = True
            self.load_audio(plan.audio_path)
        self.update_actions()

    def choose_audio(self):
        initial = str(self.audio_path.parent) if self.audio_path else ''
        path, _ = QFileDialog.getOpenFileName(
            self, 'Открыть дорожку озвучки', initial, 'Аудио (*.wav *.wave *.m4a);;Все файлы (*)',
        )
        if path:
            self.load_audio(Path(path), adjust_end=True)

    def load_audio(self, path, *, adjust_end=False):
        try:
            duration_us = probe_voice(path)
        except (OSError, ValueError, RuntimeError, TimeoutExpired) as error:
            self.error.setText(str(error))
            return
        self.audio_path = path
        self.voice_duration_us = duration_us
        self.audio_name.setText(f'{path.name} · {format_timecode(duration_us).rstrip("0").rstrip(".")}')
        self.audio_name.setToolTip(str(path))
        self.error.clear()
        if adjust_end:
            self.custom_end = False
            self.update_default_end()
        self.update_actions()

    def end_edited(self):
        self.custom_end = True

    def update_default_end(self):
        if self.voice_duration_us is not None and not self.custom_end:
            try:
                start_us = self.start.value_us()
            except ValueError:
                return
            self.end.set_us(min(self.duration_us, start_us + self.voice_duration_us))
        self.update_actions()

    def update_actions(self):
        has_audio = self.audio_path is not None
        self.preview_start.setEnabled(has_audio)
        self.export.setEnabled(has_audio)
        try:
            has_transition = self.end.value_us() < self.duration_us
        except ValueError:
            has_transition = False
        self.preview_end.setEnabled(has_audio and has_transition)
        self.preview_end.setToolTip('Конец новой озвучки и переход к исходному звуку')

    def finish(self, action):
        if self.audio_path is None:
            return
        try:
            start_us, end_us = self.start.value_us(), self.end.value_us()
            if not 0 <= start_us < end_us <= self.duration_us:
                raise ValueError('Укажите диапазон замены внутри исходного видео. Конец должен быть позже начала.')
            if end_us - start_us > self.voice_duration_us + MAX_VOICE_ROUNDING_US:
                raise ValueError('Дорожка короче выбранного диапазона. Укажите более ранний конец замены.')
        except ValueError as error:
            self.error.setText(str(error))
            return
        self.plan = RedubPlan(self.audio_path, start_us, end_us, self.original.currentData())
        self.action = action
        self.accept()

    def preview_range(self):
        if self.action == 'export':
            return None
        boundary = self.plan.end_us if self.action == 'preview_end' else self.plan.start_us
        start_us = max(0, boundary - 3_000_000)
        end_us = min(self.duration_us, start_us + 8_000_000)
        return start_us, end_us
