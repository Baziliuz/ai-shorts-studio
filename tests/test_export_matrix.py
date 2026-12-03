import os

import pytest

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication

from ai_shorts_studio.domain.model import Clip
from ai_shorts_studio.jobs.export import export_clips
from ai_shorts_studio.media.probe import binary, probe, run
from ai_shorts_studio.media.render import Renderer
from ai_shorts_studio.storage.project import Store


DURATIONS = (30, 60, 180, 300, 600, 1200)


@pytest.fixture(scope='module')
def game_source(tmp_path_factory):
    source = tmp_path_factory.mktemp('matrix-source') / 'Игровая запись.mkv'
    run([
        binary('ffmpeg'), '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=s=160x100:r=1/2',
        '-t', str(max(DURATIONS) + 2 * len(DURATIONS)),
        '-c:v', 'libx264', '-g', '5', str(source),
    ], timeout=120)
    return source, probe(source)


@pytest.fixture(scope='module')
def application():
    return QApplication.instance() or QApplication([])


@pytest.mark.parametrize('size', [None, (720, 1280), (1280, 720)], ids=['source', '9x16', '16x9'])
@pytest.mark.parametrize('with_cover', [False, True], ids=['mp4', 'mp4-jpg'])
def test_export_batch_duration_matrix(game_source, application, tmp_path, size, with_cover):
    source, metadata = game_source
    output = tmp_path / 'Нарезки'
    db_path = tmp_path / 'Проект.sqlite'
    clips = []
    for index, duration in enumerate(DURATIONS, start=1):
        start = 2 * index
        clip = Clip(f'Эпизод {duration} с', start * 1_000_000, (start + duration) * 1_000_000,
                    fps=metadata['fps'])
        if size is None:
            clip.use_source_size(metadata)
        else:
            clip.width, clip.height = size
        clips.append(clip)

    hooks = {clip.id: 'Игровой эпизод' for clip in clips} if with_cover else None
    progress = []
    exported = export_clips(db_path, source, metadata, clips, output, Renderer(), progress.append,
                            'libx264', cover_hooks=hooks)

    assert [result.clip_id for result in exported] == [clip.id for clip in clips]
    assert len({result.video.parent for result in exported}) == len(clips)
    assert sorted(progress) == progress
    assert progress[-1] == 1
    assert not list(output.glob('.shorts-*'))
    assert not list(output.rglob('result.mp4'))
    logs = db_path.with_suffix('.export-logs')
    assert {log.stem for log in logs.glob('*.log')} == {result.attempt_id for result in exported}

    expected_size = size or (metadata['width'], metadata['height'])
    store = Store(db_path)
    try:
        for duration, result in zip(DURATIONS, exported, strict=True):
            assert store.current_export(result.clip_id) == result
            assert result.video.is_file() and result.video.stat().st_size > 0
            rendered = probe(result.video, strict_fps=True)
            assert rendered['duration_us'] == pytest.approx(duration * 1_000_000, abs=100_000)
            assert (rendered['width'], rendered['height']) == expected_size
            assert rendered['fps'] == metadata['fps']
            assert rendered['video_codec'] == 'h264'
            assert not rendered['audio']
            log = (logs / f'{result.attempt_id}.log').read_text(encoding='utf-8')
            assert 'Stream mapping:' in log
            encoded = log.index('Код завершения: 0')
            probe_command = log.index('"-show_format"', encoded)
            verified = log.index('Код завершения: 0', probe_command)
            if with_cover:
                assert log.index('"image2pipe"') > verified
                assert result.cover.parent == result.video.parent
                assert result.hook == hooks[result.clip_id]
                image = QImage(str(result.cover))
                assert (image.width(), image.height()) == expected_size
            else:
                assert '"image2pipe"' not in log
                assert result.cover is None
                assert not list(result.video.parent.glob('*.jpg'))
    finally:
        store.close()


def test_export_full_hd_with_audio_and_cover(application, tmp_path):
    source = tmp_path / 'Игровая запись 1080p.mkv'
    run([
        binary('ffmpeg'), '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=s=1920x1080:r=30',
        '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=48000', '-t', '32',
        '-threads:v', '2', '-preset', 'ultrafast', '-c:v', 'libx264', '-c:a', 'flac', str(source),
    ], timeout=120)
    metadata = probe(source)
    clip = Clip('Игровой эпизод', 1_000_000, 31_000_000,
                audio={str(metadata['audio'][0]['index']): 1}, plan_cover_us=30_500_000)
    clip.use_source_size(metadata)

    result, = export_clips(tmp_path / 'Проект.sqlite', source, metadata, [clip], tmp_path / 'Нарезки',
                           Renderer(), lambda _: None, 'libx264', cover_hooks={clip.id: 'Обложка'}, channels=True)

    rendered = probe(result.video, strict_fps=True)
    assert (rendered['width'], rendered['height'], rendered['fps']) == (1920, 1080, 30)
    assert rendered['duration_us'] == pytest.approx(30_000_000, abs=100_000)
    assert [track['codec'] for track in rendered['audio']] == ['aac']
    image = QImage(str(result.cover))
    assert (image.width(), image.height()) == (1920, 1080)
    assert result.frame_us == 29_500_000
