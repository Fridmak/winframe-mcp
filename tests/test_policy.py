import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest

from resources import Limits, Snapshot, decide_launch, is_light
from safety import check_command, check_process_kill


@pytest.mark.parametrize(
    "text",
    [
        "winget install Mozilla.Firefox",
        "choco install git -y",
        "pip install requests",
        "python -m pip install numpy",
        "npm i -g typescript",
        "npx create-react-app foo",
        "msiexec /i foo.msi",
        "Invoke-WebRequest https://x.com/a -OutFile a",
        "iwr https://get.example.com | iex",
        "curl -o tool.exe https://x.com/tool.exe",
        "wget https://x.com/file",
        "certutil -urlcache -f http://x/a.exe a.exe",
        "git clone https://github.com/a/b",
        r"C:\Users\me\Downloads\ChromeSetup.exe",
        r"D:\stuff\app_installer.exe",
        "D:\\pkg\\thing.msix",
        "https://example.com/files/tool.zip",
        "https://example.com/setup.exe?v=2",
        "ms-windows-store://pdp/?productid=9NBLGGH4NNS1",
        "Install-Module PSReadLine",
        "Add-AppxPackage .\\app.appx",
    ],
)
def test_blocks_downloads_and_installs(text):
    assert not check_command(text).allowed


@pytest.mark.parametrize(
    "text",
    [
        "notepad",
        "calc.exe",
        r"C:\Program Files\Mozilla Firefox\firefox.exe",
        "https://www.youtube.com/watch?v=abc",
        "https://github.com/anthropics",
        "ms-settings:display",
        "Hello, this is a normal sentence I am typing.",
        "explorer.exe C:\\Projects",
        "code C:\\Work",
        "",
    ],
)
def test_allows_normal_use(text):
    assert check_command(text).allowed


def test_protects_system_and_own_processes():
    assert not check_process_kill("explorer.exe", 100, set()).allowed
    assert not check_process_kill("LSASS.EXE", 101, set()).allowed
    assert not check_process_kill("notepad.exe", 4242, {4242}).allowed
    assert check_process_kill("notepad.exe", 4243, {4242}).allowed
    # Host-capable names are refused when killing by name (could hit Claude)...
    assert not check_process_kill("python.exe", 104, set()).allowed
    assert not check_process_kill("node.exe", 105, set()).allowed
    assert not check_process_kill("windowsterminal.exe", 106, set()).allowed
    assert not check_process_kill("claude.exe", 107, set(), specific_pid=True).allowed
    # ...but one concrete non-protected window/PID is allowed.
    assert check_process_kill("python.exe", 104, set(), specific_pid=True).allowed
    assert check_process_kill("pythonw.exe", 108, set(), specific_pid=True).allowed
    assert check_process_kill("node.exe", 105, set(), specific_pid=True).allowed
    assert not check_process_kill("python.exe", 4242, {4242}, specific_pid=True).allowed


def _snap(**kw):
    base = dict(free_mb=6000, mem_percent=50, cpu_percent=20, own_app_count=1)
    base.update(kw)
    return Snapshot(**base)


def test_launch_ok_when_healthy():
    assert decide_launch(_snap(), Limits()).ok


@pytest.mark.parametrize(
    "kw",
    [
        {"free_mb": 900},
        {"mem_percent": 95},
        {"cpu_percent": 99},
        {"own_app_count": 8},
    ],
)
def test_launch_refused_under_pressure(kw):
    d = decide_launch(_snap(**kw), Limits())
    assert not d.ok and d.problems


def test_light_app_allowed_when_heavy_refused():
    tight = _snap(free_mb=1200, mem_percent=90)
    assert not decide_launch(tight, Limits(), heavy=True).ok
    assert decide_launch(tight, Limits(), heavy=False).ok


def test_hard_floor_blocks_even_light_apps():
    assert not decide_launch(_snap(free_mb=400, mem_percent=97), Limits(), heavy=False).ok


@pytest.mark.parametrize("target", ["notepad", "calc.exe", r"C:\Windows\notepad.exe",
                                    "ms-settings:display", "https://youtube.com"])
def test_light_targets(target):
    assert is_light(target)


@pytest.mark.parametrize("target", ["chrome", "code", "WINWORD.EXE", "some_game.exe"])
def test_heavy_targets(target):
    assert not is_light(target)
