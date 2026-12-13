#!/usr/bin/env python3
"""PYMAXX: source (folder/zip) -> release binary -> .deb -> install.

Run: python3 build_deb.py      (Ubuntu 26.04 / 26.10, Debian, proot-distro Ubuntu)
"""
import hashlib
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import zipfile
from pathlib import Path

CACHE = Path.home() / ".cache" / "pymaxx-build"
LOG = CACHE / "build.log"
MIN_RUST = (1, 80)

BUILD_DEPS = """build-essential pkg-config curl ca-certificates dpkg-dev
libx11-dev libxcursor-dev libxrandr-dev libxi-dev libxinerama-dev
libxkbcommon-dev libwayland-dev libgl-dev libfontconfig-dev python3-pil""".split()

RUNTIME_DEPS = """libgcc-s1 libgl1 libx11-6 libxcursor1 libxrandr2 libxi6
libxinerama1 libxkbcommon0 libxkbcommon-x11-0 libwayland-client0
libfontconfig1""".split()

# Not required (app degrades gracefully without it, e.g. on Wayland), but
# on X11 it lets PYMAXX start the system-terminal window minimized and
# restore/focus the same window on a repeat open, instead of a new one.
# Listed as "Recommends", not "Depends" -> apt installs it by default but
# PYMAXX still runs fine if it's missing or refused.
RECOMMENDS = ["wmctrl"]


class Fail(Exception):
    pass


class Progress:
    """Bottom line: overall %, stage %, elapsed time. Redrawn every second."""

    def __init__(self):
        self.lock = threading.RLock()
        self.total = 0.0
        self.low, self.high = 0, 0
        self.name, self.detail = "", ""
        self.start = time.monotonic()
        self.active = False
        self.tty = sys.stdout.isatty()

    def text(self):
        filled = int(self.total // 5)
        m, s = divmod(int(time.monotonic() - self.start), 60)
        line = (f"[{'#' * filled}{'-' * (20 - filled)}] {int(self.total):3d}% "
                f"{self.name} {self.detail} {m:02d}:{s:02d}")
        return line[:shutil.get_terminal_size().columns - 1]

    def draw(self):
        if self.active and self.tty:
            print("\r\033[K\033[1;32m" + self.text() + "\033[0m",
                  end="", flush=True)

    def log(self, line):
        with self.lock:
            clear = "\r\033[K" if self.tty else ""
            print(clear + line.rstrip(), flush=True)
            self.draw()

    def stage(self, name, low, high):
        with self.lock:
            self.name, self.low, self.high = name, low, high
            self.detail = ""
            self.total = max(self.total, low)
            self.active = True
        self.log(f"\n\033[1;36m==> {name} ({int(self.total)}%)\033[0m")
        if not self.tty:
            print(self.text(), flush=True)

    def update(self, fraction, detail=""):
        with self.lock:
            before = int(self.total)
            value = self.low + (self.high - self.low) * min(fraction, 1.0)
            self.total = max(self.total, value)
            self.detail = detail
            if self.tty:
                self.draw()
            elif int(self.total) != before:
                print(self.text(), flush=True)

    def pause(self):
        with self.lock:
            if self.active and self.tty:
                print("\r\033[K", end="", flush=True)
            self.active = False

    def tick(self):
        while True:
            time.sleep(1)
            with self.lock:
                self.draw()


BAR = Progress()


def step(text):
    BAR.log(f"\n\033[1;36m==> {text}\033[0m")


def track(line):
    """Turn cargo / apt progress lines into percentages. True = hide line."""
    m = re.search(r"Building\s+\[.*?\]\s+(\d+)/(\d+)", line)
    if m:
        done, total = int(m[1]), int(m[2])
        BAR.update(done / total,
                   f"- {done * 100 // total}% ({done}/{total} units)")
        return True
    m = re.match(r"(dlstatus|pmstatus):[^:]*:([\d.]+):", line)
    if m:
        pct = float(m[2]) / 100
        if m[1] == "dlstatus":
            BAR.update(pct * 0.4, f"download {pct:.0%}")
        else:
            BAR.update(0.4 + pct * 0.6, f"install {pct:.0%}")
        return True
    return False


def run(cmd, cwd=None, env=None):
    """Run a command, show output live, keep a log, stop on failure."""
    line = "$ " + shlex.join(map(str, cmd))
    BAR.log(line)
    with LOG.open("a", encoding="utf-8") as log:
        log.write(line + "\n")
        proc = subprocess.Popen(
            list(map(str, cmd)), cwd=cwd, env=env, text=True, errors="replace",
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        for out in proc.stdout:
            if not track(out):
                BAR.log(out)
                log.write(out)
        if proc.wait() != 0:
            raise Fail(f"Command fail aayiduchu (exit {proc.returncode}): {line}")


def root_cmd(*cmd):
    if os.geteuid() == 0:
        return list(cmd)
    if not shutil.which("sudo"):
        raise Fail("sudo illa. root user-a run pannunga.")
    return ["sudo", *cmd]


def run_root(*cmd):
    """sudo may ask for a password: hide the bar while it does."""
    if os.geteuid() != 0:
        if not shutil.which("sudo"):
            raise Fail("sudo illa. root user-a run pannunga.")
        BAR.pause()
        subprocess.run(["sudo", "-v"], check=True)
        BAR.active = True
    run(root_cmd(*cmd))


def ask_path(prompt):
    raw = input(prompt).strip()
    if len(raw) > 1 and raw[0] == raw[-1] and raw[0] in "'\"":
        raw = raw[1:-1]
    raw = raw.replace("\\ ", " ")
    if not raw:
        raise Fail("Path kudukkala.")
    return Path(os.path.expandvars(raw)).expanduser().resolve()


LOGO_MAGIC = (b"\x89PNG", b"\xff\xd8\xff", b"RIFF", b"BM", b"GIF8",
              b"\x00\x00\x01\x00")

# Runs with the system Python, which gets python3-pil from apt.
LOGO_SCRIPT = """
import sys
from PIL import Image, ImageOps
src, root = sys.argv[1], sys.argv[2] + "/assets/branding/"
logo = ImageOps.exif_transpose(Image.open(src)).convert("RGBA")

def fit(w, h):
    img = ImageOps.contain(logo, (w, h), Image.LANCZOS)
    canvas = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    canvas.paste(img, ((w - img.width) // 2, (h - img.height) // 2))
    return canvas

for n in (16, 24, 32, 48, 64, 128, 256, 512):
    fit(n, n).save(root + f"icons/pymaxx-{n}.png")
# The app embeds these two at compile time (splash, About, window icon).
open(root + "pymaxx-logo-512.rgba", "wb").write(fit(512, 341).tobytes())
open(root + "pymaxx-icon-256.rgba", "wb").write(fit(256, 256).tobytes())
"""


def ask_until_ok(prompt, check):
    """Wrong path? Say why and ask again, before any work starts."""
    while True:
        try:
            path = ask_path(prompt)
            check(path)
            return path
        except (Fail, OSError) as e:
            print(f"   {e}\n   Marupadiyum kudunga.")


def check_source(path):
    """Look inside now, so a wrong zip is rejected at the question itself."""
    if path.is_dir():
        tomls = [t.read_text(encoding="utf-8", errors="replace")
                 for t in path.rglob("Cargo.toml")]
    elif path.is_file() and zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as z:
            tomls = [z.read(n).decode("utf-8", "replace")
                     for n in z.namelist() if Path(n).name == "Cargo.toml"]
    else:
        raise Fail("Folder-um illa, zip-um illa.")
    names = [m[1] for t in tomls
             if (m := re.search(r'^name\s*=\s*"([^"]+)"', t, re.M))]
    if "pymaxx" not in names:
        found = ", ".join(names) or "Cargo.toml-e illa"
        raise Fail("Idhu PYMAXX (pure_rust.zip) project illa. "
                   f"Ulla irukkaradhu: {found}")


def check_out(path):
    path.mkdir(parents=True, exist_ok=True)
    if not os.access(path, os.W_OK):
        raise Fail("Andha folder-la ezhudha mudiyaadhu.")


def check_logo(path):
    if not path.is_file():
        raise Fail("Logo file illa.")
    with path.open("rb") as f:
        if not f.read(8).startswith(LOGO_MAGIC):
            raise Fail("PNG / JPG / WEBP / BMP / GIF / ICO mattum (SVG venaam).")


def preflight():
    CACHE.mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(CACHE).free / 1e9
    if free < 6:
        raise Fail(f"Disk-la {free:.1f} GB dhaan irukku. 6 GB venum.")
    for url in ("https://index.crates.io/config.json",
                "https://static.rust-lang.org/rustup/release-stable.toml"):
        try:
            urllib.request.urlopen(url, timeout=20).close()
        except OSError as e:
            raise Fail(f"Internet check fail: {url} ({e})")
    if os.geteuid() != 0:
        if not shutil.which("sudo"):
            raise Fail("sudo illa. root user-a run pannunga.")
        subprocess.run(["sudo", "-v"], check=True)

        def keep_alive():
            # So no password prompt appears halfway through a long build.
            while True:
                time.sleep(50)
                subprocess.run(["sudo", "-n", "-v"], capture_output=True)

        threading.Thread(target=keep_alive, daemon=True).start()


def apply_logo(project, logo):
    """Work on a copy so the original project is never changed."""
    work = CACHE / "work"
    shutil.rmtree(work, ignore_errors=True)
    shutil.copytree(project, work,
                    ignore=shutil.ignore_patterns("target", "dist", ".git"))
    run(["/usr/bin/python3", "-c", LOGO_SCRIPT, logo, work])
    return work


def is_project(folder):
    toml = folder / "Cargo.toml"
    return toml.is_file() and re.search(
        r'^name\s*=\s*"pymaxx"', toml.read_text(encoding="utf-8"), re.M
    ) is not None


def find_project(source):
    if source.is_file() and source.suffix.lower() == ".zip":
        step("Zip extract pannuren")
        dest = CACHE / "source"
        shutil.rmtree(dest, ignore_errors=True)
        with zipfile.ZipFile(source) as z:
            z.extractall(dest)
        source = dest
    if not source.is_dir():
        raise Fail(f"Folder/zip illa: {source}")
    candidates = [source, *(t.parent for t in source.rglob("Cargo.toml"))]
    for folder in candidates:
        if is_project(folder):
            return folder
    raise Fail(f"pymaxx Cargo.toml kedaikkala: {source}")


def rust_version(cargo):
    try:
        out = subprocess.run(
            [cargo.with_name("rustc"), "--version"],
            capture_output=True, text=True, check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        return (0, 0)
    m = re.search(r"rustc (\d+)\.(\d+)", out)
    return (int(m[1]), int(m[2])) if m else (0, 0)


def ensure_rust():
    home_bin = Path.home() / ".cargo" / "bin"
    os.environ["PATH"] = f"{home_bin}{os.pathsep}{os.environ['PATH']}"
    cargo = shutil.which("cargo")
    if cargo and rust_version(Path(cargo)) >= MIN_RUST:
        return cargo
    step("Rust install pannuren (rustup)")
    script = CACHE / "rustup-init.sh"
    run(["curl", "--retry", "5", "--proto", "=https", "--tlsv1.2", "-sSfL",
         "https://sh.rustup.rs", "-o", script])
    run(["sh", script, "-y", "--profile", "minimal",
         "--default-toolchain", "stable"])
    cargo = home_bin / "cargo"
    if not cargo.is_file():
        raise Fail("Rust install aagala.")
    return str(cargo)


def build_env():
    env = dict(os.environ)
    env["CARGO_NET_RETRY"] = "10"
    env["CARGO_TARGET_DIR"] = str(CACHE / "target")
    env.pop("CARGO_BUILD_TARGET", None)
    env["CARGO_TERM_PROGRESS_WHEN"] = "always"
    env["CARGO_TERM_PROGRESS_WIDTH"] = "80"
    env["CARGO_TERM_COLOR"] = "never"
    if env.get("TERM", "dumb") == "dumb":
        env["TERM"] = "xterm"
    try:
        kb = int(re.search(r"MemTotal:\s+(\d+)",
                           Path("/proc/meminfo").read_text())[1])
    except (OSError, TypeError):
        kb = 0
    if kb and kb < 7_000_000:
        BAR.log("RAM kammi: memory kaaga build settings kuraikkiren.")
        env["CARGO_PROFILE_RELEASE_LTO"] = "off"
        env["CARGO_PROFILE_RELEASE_CODEGEN_UNITS"] = "16"
        env["CARGO_BUILD_JOBS"] = "2" if kb > 3_000_000 else "1"
    return env


def check_binary(binary):
    if not binary.is_file():
        raise Fail(f"Binary uruvaagala: {binary}")
    data = binary.read_bytes()
    if data[:4] != b"\x7fELF" or len(data) < 1_000_000:
        raise Fail("Idhu unmaiyana release binary illa. Package pannala.")
    BAR.log(f"Binary OK: {len(data) / 1e6:.1f} MB, ELF")
    return data


def make_deb(project, data, out_dir):
    toml = (project / "Cargo.toml").read_text(encoding="utf-8")
    version = re.search(r'^version\s*=\s*"([^"]+)"', toml, re.M)[1]
    arch = subprocess.run(["dpkg", "--print-architecture"], check=True,
                          capture_output=True, text=True).stdout.strip()
    # Lowest glibc this binary really needs.
    found = [tuple(map(int, v.split(b".")))
             for v in re.findall(rb"GLIBC_(\d+\.\d+)", data)]
    libc = "libc6"
    if found:
        libc += " (>= %d.%d)" % max(found)

    with tempfile.TemporaryDirectory(dir=CACHE) as tmp:
        stage = Path(tmp) / "pkg"

        def put(src, dest, mode=0o644):
            src = project / src
            if not src.is_file():
                raise Fail(f"File missing: {src}")
            target = stage / dest
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, target)
            target.chmod(mode)

        exe = stage / "usr/bin/pymaxx"
        exe.parent.mkdir(parents=True)
        exe.write_bytes(data)
        exe.chmod(0o755)
        put("packaging/pymaxx.desktop", "usr/share/applications/pymaxx.desktop")
        put("packaging/pymaxx.appdata.xml",
            "usr/share/metainfo/pymaxx.appdata.xml")
        put("LICENSE", "usr/share/doc/pymaxx/copyright")
        put("README.md", "usr/share/doc/pymaxx/README.md")
        for n in (16, 24, 32, 48, 64, 128, 256, 512):
            put(f"assets/branding/icons/pymaxx-{n}.png",
                f"usr/share/icons/hicolor/{n}x{n}/apps/pymaxx.png")

        files = sorted(p for p in stage.rglob("*") if p.is_file())
        size = sum(p.stat().st_size for p in files) // 1024 + 1
        control = stage / "DEBIAN"
        control.mkdir()
        (control / "control").write_text(
            f"Package: pymaxx\nVersion: {version}\nArchitecture: {arch}\n"
            f"Maintainer: PYMAXX contributors\nInstalled-Size: {size}\n"
            f"Section: devel\nPriority: optional\n"
            f"Depends: {', '.join([libc, *RUNTIME_DEPS])}\n"
            f"Recommends: {', '.join(RECOMMENDS)}\n"
            f"Description: PYMAXX native Rust Python IDE\n"
            f" Includes minimize/restore of the system-terminal window on\n"
            f" X11 when wmctrl is present (see Recommends).\n",
            encoding="utf-8")
        (control / "md5sums").write_text("".join(
            f"{hashlib.md5(p.read_bytes()).hexdigest()}  "
            f"{p.relative_to(stage).as_posix()}\n" for p in files))
        for folder in [stage, *stage.rglob("*")]:
            if folder.is_dir():
                folder.chmod(0o755)

        name = f"pymaxx_{version}_{arch}.deb"
        built = Path(tmp) / name
        run(["dpkg-deb", "--root-owner-group", "--build", stage, built])
        final = out_dir / name
        shutil.copyfile(built, final)
    return final


def main():
    if "com.termux" in os.environ.get("PREFIX", ""):
        raise Fail(
            "Termux-la nera build aagadhu (GUI illa). Ippadi pannunga:\n"
            "  pkg install proot-distro\n"
            "  proot-distro install ubuntu\n"
            "  proot-distro login ubuntu --shared-tmp\n"
            "  apt update && apt install -y python3\n"
            "  (appuram indha script-a anga run pannunga)")
    if not sys.platform.startswith("linux") or not shutil.which("apt-get"):
        raise Fail("Ubuntu/Debian mattum dhaan support.")
    if os.environ.get("SUDO_USER"):
        raise Fail("'sudo' podaama run pannunga: python3 build_deb.py")

    source = ask_until_ok("1) pure rust folder (illa zip) path: ",
                          check_source)
    out_dir = ask_until_ok("2) .deb endha folder-la save pannanum: ",
                           check_out)
    logo = ask_until_ok("3) logo image path: ", check_logo)
    print("Checking: disk, internet, sudo ...")
    preflight()
    LOG.write_text("")
    project = find_project(source)
    print(f"Project: {project}")

    threading.Thread(target=BAR.tick, daemon=True).start()
    apt = ["env", "DEBIAN_FRONTEND=noninteractive", "apt-get",
           "-o", "DPkg::Lock::Timeout=900", "-o", "Acquire::Retries=5"]
    status = [*apt, "-o", "APT::Status-Fd=1"]

    BAR.stage("[1/5] System libraries", 0, 15)
    run_root(*apt, "update")
    BAR.update(0.1)
    run_root(*status, "install", "-y", *BUILD_DEPS, *RUNTIME_DEPS)

    BAR.stage("[2/5] Rust", 15, 20)
    cargo = ensure_rust()
    project = apply_logo(project, logo)

    BAR.stage("[3/5] Release build", 20, 90)
    env = build_env()
    # Never package a binary left over from an earlier run.
    binary = CACHE / "target" / "release" / "pymaxx"
    binary.unlink(missing_ok=True)
    run([cargo, "build", "--release", "--locked"], cwd=project, env=env)
    data = check_binary(binary)

    BAR.stage("[4/5] .deb package", 90, 94)
    deb = make_deb(project, data, out_dir)
    run(["dpkg-deb", "--info", deb])
    run(["dpkg-deb", "--contents", deb])

    BAR.stage("[5/5] Install", 94, 100)
    run_root(*status, "install", "-y", "--reinstall", deb)
    installed = Path("/usr/bin/pymaxx")
    if not installed.is_file() or installed.read_bytes() != data:
        raise Fail("Install verify fail: /usr/bin/pymaxx match aagala.")

    BAR.update(1.0, "OK")
    BAR.log("")
    BAR.pause()
    step("MUDINJADHU - 100%")
    print(f".deb : {deb} ({deb.stat().st_size / 1e6:.1f} MB)")
    print("Run  : pymaxx")


if __name__ == "__main__":
    try:
        main()
    except (Fail, OSError, zipfile.BadZipFile, subprocess.CalledProcessError) as e:
        BAR.pause()
        print(f"\n\033[1;31m{int(BAR.total)}%-la ninnuduchu. ERROR: {e}\033[0m\nLog: {LOG}", file=sys.stderr)
        sys.exit(1)
    except (KeyboardInterrupt, EOFError):
        BAR.pause()
        sys.exit("\nNiruthapattadhu.")
