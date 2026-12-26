from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NATIVE_DIR = ROOT / "native"
VENDOR_DIR = NATIVE_DIR / "vendor"
CORE_DIR = ROOT / "core"

STRETCH_REPO = "https://github.com/Signalsmith-Audio/signalsmith-stretch.git"
LINEAR_REPO = "https://github.com/Signalsmith-Audio/linear.git"


def _run(cmd: list[str], cwd: Path | None = None) -> None:
    print(">", " ".join(cmd))
    subprocess.run(cmd, cwd=str(cwd) if cwd else None, check=True)


def ensure_sources() -> tuple[Path, Path]:
    VENDOR_DIR.mkdir(parents=True, exist_ok=True)
    stretch_dir = VENDOR_DIR / "signalsmith-stretch"
    linear_dir = VENDOR_DIR / "signalsmith-linear"

    git = shutil.which("git")
    if not stretch_dir.exists():
        if not git:
            raise RuntimeError("Не найден git для скачивания исходников Signalsmith Stretch.")
        _run([git, "clone", "--depth", "1", STRETCH_REPO, str(stretch_dir)])

    if not linear_dir.exists():
        if not git:
            raise RuntimeError("Не найден git для скачивания исходников Signalsmith Linear.")
        _run([git, "clone", "--depth", "1", LINEAR_REPO, str(linear_dir)])

    return stretch_dir, linear_dir


def _find_vs_vcvars() -> Path | None:
    pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    vswhere = Path(pf86) / "Microsoft Visual Studio" / "Installer" / "vswhere.exe"
    if not vswhere.is_file():
        return None
    proc = subprocess.run(
        [str(vswhere), "-latest", "-products", "*", "-requires", "Microsoft.VisualStudio.Component.VC.Tools.x86.x64", "-property", "installationPath"],
        capture_output=True,
        text=True,
    )
    inst = proc.stdout.strip()
    if not inst:
        return None
    vc = Path(inst) / "VC" / "Auxiliary" / "Build" / "vcvars64.bat"
    return vc if vc.is_file() else None


def build() -> Path:
    stretch_dir, _linear_dir = ensure_sources()
    src = NATIVE_DIR / "signalsmith_rt.cpp"
    inc_flags = [f"-I{stretch_dir}", f"-I{VENDOR_DIR}"]

    if sys.platform == "win32":
        out = CORE_DIR / "signalsmith_rt.dll"
        gxx = shutil.which("g++")
        clangxx = shutil.which("clang++")
        cl = shutil.which("cl")

        if gxx:
            _run([gxx, "-O3", "-std=c++11", "-shared", "-static-libgcc", "-static-libstdc++",
                  *inc_flags, str(src), "-o", str(out)])
            return out
        if clangxx:
            _run([clangxx, "-O3", "-std=c++11", "-shared", *inc_flags, str(src), "-o", str(out)])
            return out
        if cl:
            _run([cl, "/O2", "/EHsc", "/LD", f"/I{stretch_dir}", f"/I{VENDOR_DIR}", str(src), f"/Fe:{out}"], cwd=NATIVE_DIR)
            return out
        vcvars = _find_vs_vcvars()
        if vcvars:
            cmd = f'call "{vcvars}" && cl /O2 /EHsc /LD /I"{stretch_dir}" /I"{VENDOR_DIR}" "{src}" /Fe:"{out}"'
            print(">", cmd)
            subprocess.run(cmd, shell=True, check=True, cwd=str(NATIVE_DIR))
            return out
        raise RuntimeError(
            "На Windows не найден C++-компилятор (g++, clang++ или MSVC cl).\n"
            "Установите компилятор одной командой:\n"
            "  winget install BrechtSanders.WinLibs.POSIX.UCRT\n"
            "и перезапустите терминал."
        )

    out_name = "libsignalsmith_rt.dylib" if sys.platform == "darwin" else "libsignalsmith_rt.so"
    out = CORE_DIR / out_name
    cxx = shutil.which("g++") or shutil.which("clang++")
    if not cxx:
        raise RuntimeError("Не найден C++-компилятор (установите g++: sudo apt install -y g++).")
    _run([cxx, "-O3", "-std=c++11", "-shared", "-fPIC", *inc_flags, str(src), "-o", str(out)])
    return out


if __name__ == "__main__":
    result = build()
    print(f"Готово: {result}")