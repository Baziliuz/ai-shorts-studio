import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier

import pytest

from ai_shorts_studio.domain.model import Clip
from ai_shorts_studio.jobs.export import export_clips
from ai_shorts_studio.media.probe import binary, probe, run
from ai_shorts_studio.media.render import Cancelled, Renderer
from ai_shorts_studio.storage.project import Store


def test_repeat_export_preserves_previous_result_on_cancellation_and_restart(tmp_path):
    source = tmp_path / "Запись игры.mkv"
    run([binary("ffmpeg"), "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=160x90:r=5:d=31",
         "-c:v", "libx264", str(source)])
    db_path = tmp_path / "Проект.sqlite"
    folder = tmp_path / "Нарезки"
    folder.mkdir()
    metadata = probe(source)
    clip = Clip("Первый момент", 0, 30_000_000)
    clip.use_source_size(metadata)

    previous, = export_clips(db_path, source, metadata, [clip], folder, Renderer(), lambda _: None, "libx264")
    old_bytes = previous.video.read_bytes()
    renderer = Renderer()
    with pytest.raises(Cancelled):
        export_clips(db_path, source, metadata, [clip], folder, renderer, lambda _: renderer.cancel(), "libx264")

    reopened = Store(db_path)
    try:
        assert reopened.current_export(clip.id) == previous
        assert list(folder.iterdir()) == [previous.video.parent]
    finally:
        reopened.close()

    current, = export_clips(db_path, source, metadata, [clip], folder, Renderer(), lambda _: None, "libx264")
    reopened = Store(db_path)
    try:
        assert reopened.current_export(clip.id) == current
        assert current.video != previous.video
        assert previous.video.read_bytes() == old_bytes
    finally:
        reopened.close()


def test_migrate_completed_export_and_rollback_interrupted_confirmation(tmp_path):
    path = tmp_path / "previous.sqlite"
    with sqlite3.connect(path) as legacy:
        legacy.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY, status TEXT, output TEXT)")
        legacy.execute("INSERT INTO jobs VALUES ('clip','completed',?)", (str(tmp_path / "previous.mp4"),))
        legacy.execute("PRAGMA user_version=2")
    legacy.close()

    store = Store(path)
    previous = store.current_export("clip")
    assert previous.video == tmp_path / "previous.mp4"
    assert path.with_name(path.name + ".v2-backup.sqlite").exists()

    def cancel():
        raise Cancelled()

    from ai_shorts_studio.storage.project import ExportResult
    with pytest.raises(Cancelled):
        store.confirm_export(ExportResult("attempt", "clip", tmp_path / "next.mp4"), cancel)
    assert store.current_export("clip") == previous
    assert store.db.execute("SELECT COUNT(*) FROM exports").fetchone()[0] == 1
    store.close()


def test_concurrent_export_attempts_in_same_folder_keep_separate_files(tmp_path):
    source = tmp_path / "Запись игры.mkv"
    run([binary("ffmpeg"), "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=160x90:r=2:d=30",
         "-c:v", "libx264", str(source)])
    metadata = probe(source)
    clip = Clip("Один клип", 0, 30_000_000)
    clip.use_source_size(metadata)
    db_path = tmp_path / "Проект.sqlite"
    Store(db_path).close()
    folder = tmp_path / "Нарезки"
    both_rendering = Barrier(2, timeout=30)

    def export():
        started = False

        def progress(_):
            nonlocal started
            if not started:
                started = True
                both_rendering.wait()

        result, = export_clips(db_path, source, metadata, [clip], folder, Renderer(), progress, "libx264")
        return result

    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = [pool.submit(export) for _ in range(2)]
        results = [attempt.result() for attempt in attempts]

    assert results[0].attempt_id != results[1].attempt_id
    assert {result.video.parent for result in results} == set(folder.iterdir())
    assert all(probe(result.video)['duration_us'] == 30_000_000 for result in results)
    logs = db_path.with_suffix('.export-logs')
    assert {path.stem for path in logs.glob('*.log')} == {result.attempt_id for result in results}
    assert not list(folder.rglob('result.mp4'))
    with closing(Store(db_path)) as store:
        assert store.current_export(clip.id) in results


def test_clip_under_30_seconds_fails_before_rendering(tmp_path, monkeypatch):
    db_path = tmp_path / 'Проект.sqlite'
    folder = tmp_path / 'Нарезки'
    clip = Clip('Короткий клип', 0, 29_999_999)
    failures = []
    renderer = Renderer()

    def render(*args, **kwargs):
        pytest.fail('FFmpeg запущен для клипа короче 30 секунд')

    monkeypatch.setattr(renderer, 'render', render)
    monkeypatch.setattr('ai_shorts_studio.jobs.export.choose_encoder', lambda _: 'libx264')
    assert export_clips(db_path, tmp_path / 'source.mp4', {'duration_us': 30_000_000}, [clip], folder,
                        renderer, lambda _: None, on_failure=failures.append) == []
    failure, = failures
    assert failure.clip == clip
    assert 'не менее 30 секунд' in failure.error
    assert not list(folder.iterdir())
    with closing(Store(db_path)) as store:
        assert store.current_export(clip.id) is None
