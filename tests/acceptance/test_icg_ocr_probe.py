"""Приёмка: распознавание текста Windows — «работает» только после настоящего распознавания (пилот JARVIS Code)."""
import os
import re

import pytest

from icg import discover as D

POWERSHELL = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"


def _windows_listing(monkeypatch, listing="en-US,ru|1|1"):
    monkeypatch.setattr(D.os, "name", "nt")
    monkeypatch.setattr(D.os.path, "exists", lambda p: True)
    monkeypatch.setattr(D, "run", lambda *a, **k: (0, listing))


def _ocr(monkeypatch):
    return {p["id"]: p for p in D.scan_windows_ocr_tts()[0]}.get("tool:windows-ocr")


def test_probe_phrase_is_plain_latin_and_digits():
    assert re.fullmatch(r"[A-Z0-9 ]{6,30}", D.OCR_PROBE_TEXT)
    assert re.search(r"\d", D.OCR_PROBE_TEXT) and re.search(r"[A-Z]", D.OCR_PROBE_TEXT)


def test_ocr_is_ok_only_when_the_probe_confirms(monkeypatch):
    _windows_listing(monkeypatch)
    monkeypatch.setattr(D, "probe_windows_ocr", lambda exe: (True, D.OCR_PROBE_TEXT))
    p = _ocr(monkeypatch)
    assert p["status"] == "ok" and not p["why"] and p["caps"] == ["ai.ocr"]
    monkeypatch.setattr(D, "probe_windows_ocr", lambda exe: (False, "распознан пустой текст"))
    p = _ocr(monkeypatch)
    assert p["status"] == "found" and "распознавание" in p["why"]


def test_no_recognizer_languages_means_no_probe_and_no_provider(monkeypatch):
    _windows_listing(monkeypatch, "|1|1")

    def must_not_run(exe):
        raise AssertionError("проверка распознавания без языков не нужна")

    monkeypatch.setattr(D, "probe_windows_ocr", must_not_run)
    assert _ocr(monkeypatch) is None


def test_speech_and_transcoding_are_not_promoted_by_this_task(monkeypatch):
    _windows_listing(monkeypatch)
    monkeypatch.setattr(D, "probe_windows_ocr", lambda exe: (True, D.OCR_PROBE_TEXT))
    found = {p["id"]: p for p in D.scan_windows_ocr_tts()[0]}
    assert found["tool:windows-tts"]["status"] == "found"
    assert found["tool:windows-transcode"]["status"] == "found"


def test_probe_accepts_the_phrase_regardless_of_case_and_spacing(monkeypatch):
    noisy = "шум\n" + "  ".join(D.OCR_PROBE_TEXT.lower().split()) + "\n"
    monkeypatch.setattr(D, "run", lambda *a, **k: (0, noisy))
    ok, text = D.probe_windows_ocr(POWERSHELL)
    assert ok, text


@pytest.mark.parametrize("rc, out", [(0, "совсем другой текст"), (0, ""), (None, ""), (1, "ICG")])
def test_probe_rejects_other_text_timeouts_and_errors(monkeypatch, rc, out):
    if out == "ICG":
        out = D.OCR_PROBE_TEXT                  # the right text with a failed exit code is still not proof
    monkeypatch.setattr(D, "run", lambda *a, **k: (rc, out))
    ok, reason = D.probe_windows_ocr(POWERSHELL)
    assert not ok and reason


@pytest.mark.skipif(os.name != "nt" or not os.path.exists(POWERSHELL), reason="WinRT OCR есть только в Windows")
def test_real_windows_ocr_reads_the_probe_phrase_on_this_machine():
    """No mocks: the probe draws the phrase, Windows recognizes it, the probe compares."""
    ok, text = D.probe_windows_ocr(POWERSHELL)
    assert ok, f"распознавание не подтвердилось: {text}"
