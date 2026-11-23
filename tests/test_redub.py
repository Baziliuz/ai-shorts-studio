import array
import json
from pathlib import Path
import subprocess

import pytest

from ai_shorts_studio.media.probe import binary, probe, run
from ai_shorts_studio.media.redub import RedubPlan, RedubRenderer, probe_voice
from ai_shorts_studio.media.render import Cancelled


@pytest.fixture(scope='module')
def media(tmp_path_factory):
    root = tmp_path_factory.mktemp('озвучка')
    source = root / 'исходник.mp4'
    silent = root / 'без звука.mp4'
    wav = root / 'новый голос.wav'
    m4a = root / 'новый голос.m4a'
    ffmpeg = binary('ffmpeg')
    run([ffmpeg, '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=s=160x90:r=25:d=4',
         '-f', 'lavfi', '-i', 'sine=frequency=330:sample_rate=48000:duration=4',
         '-f', 'lavfi', '-i', 'sine=frequency=660:sample_rate=48000:duration=4',
         '-map', '0:v', '-map', '1:a', '-map', '2:a', '-c:v', 'libx264', '-g', '25',
         '-c:a', 'aac', str(source)])
    run([ffmpeg, '-v', 'error', '-i', str(source), '-map', '0:v:0', '-c', 'copy', str(silent)])
    run([ffmpeg, '-v', 'error', '-f', 'lavfi', '-i', 'sine=frequency=990:sample_rate=48000:duration=1',
         '-c:a', 'pcm_s16le', str(wav)])
    run([ffmpeg, '-v', 'error', '-i', str(wav), '-c:a', 'aac', str(m4a)])
    return source, silent, wav, m4a


def video_packets(path):
    output = run([binary('ffprobe'), '-v', 'error', '-select_streams', 'v:0',
                  '-show_packets', '-show_data_hash', 'sha256', '-show_entries',
                  'packet=pts_time,duration_time,data_hash', '-of', 'json', str(path)])
    return json.loads(output)['packets']


def read_audio(path):
    raw = subprocess.check_output([binary('ffmpeg'), '-v', 'error', '-i', str(path),
                                   '-map', '0:a:0', '-ac', '1', '-ar', '16000', '-f', 'f32le', '-'],
                                  timeout=30)
    return array.array('f', raw)


def expect_tone(samples, start, end, hz):
    span = samples[round(start * 16_000):round(end * 16_000)]
    assert max(map(abs, span)) > .03
    cycles = sum(before <= 0 < after for before, after in zip(span, span[1:]))
    assert cycles / (end - start) == pytest.approx(hz, abs=8)


def test_full_redub_preserves_video_packets_and_selects_original_audio(media, tmp_path):
    source, _, wav, _ = media
    metadata = probe(source)
    assert probe_voice(wav) == 1_000_000
    plan = RedubPlan(wav, 1_000_000, 2_000_000, metadata['audio'][1]['index'])
    output = tmp_path / 'готовая озвучка.mp4'
    progress = []
    result = RedubRenderer().render_redub(source, metadata, plan, output, progress.append)
    assert Path(result) == output
    packets = video_packets(output)
    assert len(packets) == 100 and all('data_hash' in packet for packet in packets)
    assert packets == video_packets(source)
    inspection = probe(output, strict_fps=True)
    assert (inspection['width'], inspection['height'], inspection['fps']) == (160, 90, 25)
    assert inspection['duration_us'] == pytest.approx(4_000_000, abs=40_000)
    assert [track['codec'] for track in inspection['audio']] == ['aac']
    channels = run([binary('ffprobe'), '-v', 'error', '-select_streams', 'a:0',
                    '-show_entries', 'stream=channels', '-of', 'csv=p=0', str(output)])
    assert channels.strip() == '2'
    assert progress[-1] == 1
    samples = read_audio(output)
    expect_tone(samples, .80, .98, 660)
    expect_tone(samples, 1.02, 1.20, 990)
    expect_tone(samples, 1.80, 1.98, 990)
    expect_tone(samples, 2.02, 2.20, 660)


def test_preview_around_join_uses_absolute_times_and_m4a(media, tmp_path):
    source, _, _, m4a = media
    metadata = probe(source)
    assert probe_voice(m4a) == pytest.approx(1_000_000, abs=25_000)
    plan = RedubPlan(m4a, 1_000_000, 2_000_000, metadata['audio'][0]['index'])
    output = tmp_path / 'предпросмотр.mp4'
    RedubRenderer().render_redub(source, metadata, plan, output, lambda _: None,
                                 preview_range=(600_000, 2_400_000))
    assert probe(output)['duration_us'] == pytest.approx(1_800_000, abs=80_000)
    samples = read_audio(output)
    expect_tone(samples, .1, .3, 330)
    expect_tone(samples, .6, 1.2, 990)
    expect_tone(samples, 1.5, 1.7, 330)


def test_preview_starting_inside_replacement_seeks_to_correct_voice_offset(media, tmp_path):
    source, _, _, _ = media
    voice = tmp_path / 'длинная озвучка.wav'
    run([binary('ffmpeg'), '-v', 'error',
         '-f', 'lavfi', '-i', 'sine=frequency=990:sample_rate=48000:duration=0.4',
         '-f', 'lavfi', '-i', 'sine=frequency=1320:sample_rate=48000:duration=0.8',
         '-filter_complex', '[0:a][1:a]concat=n=2:v=0:a=1', '-c:a', 'pcm_s16le', str(voice)])
    plan = RedubPlan(voice, 1_000_000, 2_000_000, None)
    output = tmp_path / 'обрезанная озвучка.mp4'
    RedubRenderer().render_redub(source, probe(source), plan, output, lambda _: None,
                                 preview_range=(1_520_000, 2_360_000))
    samples = read_audio(output)
    expect_tone(samples, .08, .38, 1320)
    assert max(map(abs, samples[9600:12800])) < .005


def test_redub_source_without_audio_adds_silence_outside_replacement(media, tmp_path):
    _, source, wav, _ = media
    metadata = probe(source)
    assert not metadata['audio']
    plan = RedubPlan(wav, 1_000_000, 2_000_000, None)
    output = tmp_path / 'озвучка без исходной дорожки.mp4'
    RedubRenderer().render_redub(source, metadata, plan, output, lambda _: None)
    assert [track['codec'] for track in probe(output)['audio']] == ['aac']
    samples = read_audio(output)
    assert max(map(abs, samples[3200:12800])) < .005
    expect_tone(samples, 1.2, 1.8, 990)
    assert max(map(abs, samples[35200:44800])) < .005


def test_redub_rejects_segment_longer_than_voice_before_writing(media, tmp_path):
    source, _, wav, _ = media
    output = tmp_path / 'пока нет.mp4'
    plan = RedubPlan(wav, 1_000_000, 2_010_000, None)
    with pytest.raises(ValueError) as error:
        RedubRenderer().render_redub(source, probe(source), plan, output, lambda _: None)
    assert str(error.value)
    assert not list(tmp_path.iterdir())


def test_redub_no_overwrite_and_cancel_preserve_existing_files(media, tmp_path):
    source, _, wav, _ = media
    metadata = probe(source)
    plan = RedubPlan(wav, 1_000_000, 2_000_000, metadata['audio'][0]['index'])
    previous = tmp_path / 'предыдущая версия.mp4'
    previous.write_bytes(b'previous bytes')
    with pytest.raises(FileExistsError):
        RedubRenderer().render_redub(source, metadata, plan, previous, lambda _: None)

    output = tmp_path / 'новая версия.mp4'
    renderer = RedubRenderer()
    with pytest.raises(Cancelled):
        renderer.render_redub(source, metadata, plan, output, lambda _: renderer.cancel())
    assert previous.read_bytes() == b'previous bytes'
    assert list(tmp_path.iterdir()) == [previous]
