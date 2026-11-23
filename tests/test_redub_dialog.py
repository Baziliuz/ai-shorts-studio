import os

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtWidgets import QApplication

from ai_shorts_studio.ui import redub


def test_redub_dialog_adjusts_offset_and_checks_transition(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    voice_file = tmp_path / 'новая озвучка.m4a'
    monkeypatch.setattr(redub, 'probe_voice', lambda _: 4_000_000)
    metadata = {'duration_us': 12_000_000, 'audio': [{'index': 3, 'title': 'Микс'}]}
    dialog = redub.RedubDialog(metadata)

    assert not dialog.export.isEnabled()
    dialog.load_audio(voice_file, adjust_end=True)
    assert dialog.end.value_us() == 4_000_000
    dialog.start.set_us(2_000_000)
    dialog.update_default_end()
    assert dialog.end.value_us() == 6_000_000

    dialog.end.set_us(7_000_000)
    dialog.finish('export')
    assert dialog.plan is None
    assert 'Дорожка короче' in dialog.error.text()

    dialog.end.set_us(6_000_000)
    dialog.finish('preview_end')
    assert dialog.result() == dialog.DialogCode.Accepted
    assert dialog.plan == redub.RedubPlan(voice_file, 2_000_000, 6_000_000, 3)
    assert dialog.preview_range() == (3_000_000, 11_000_000)

    reopened = redub.RedubDialog(metadata, plan=dialog.plan)
    assert reopened.audio_path == voice_file
    assert reopened.start.value_us() == 2_000_000
    assert reopened.end.value_us() == 6_000_000
