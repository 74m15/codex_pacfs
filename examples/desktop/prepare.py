"""Build the pacfs wheel and prepare the desktop applications and assets."""
import argparse
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import NamedTemporaryFile, TemporaryDirectory
from urllib.request import urlopen
from zipfile import ZIP_DEFLATED, ZipFile


HERE = Path(__file__).resolve().parent
PROJECT = HERE.parent.parent
TERMINAL_REF = "f6f6949e7665f4198a5aa9d9e8107b506afbd11e"
TERMINAL_ARCHIVE_URL = "https://codeload.github.com/74m15/pyscript-python-terminal/zip/" + TERMINAL_REF
TERMINAL_ARCHIVE_SHA256 = "aabf72bec1c80fc7a7d244227ad239dd0c4120bdf2b6d91ae6662078b6a8883b"
MANDELBROT_REF = "f8a6e041742f47bcfcf70b9e120ae028a70f6aef"
CDN = "https://cdn.jsdelivr.net/npm/"
ASSETS = (
    ("winbox.js", "winbox@0.2.82/dist/winbox.bundle.min.js",
     "8cd0a133fc5108b392e20faca94b6a093de78c16524f25200da1d8b43b86c06a"),
    ("tailwind.js", "@tailwindcss/browser@4.1.13",
     "9cad698b24b432ff797742dda999b82a111f87fe520afae40be92381d3d14890"),
    ("lucide.mjs", "lucide@0.468.0/+esm",
     "adf43132a5c73c50472a79e6da8e7a50da8cb6f28ca52b4ca20be512bdb86f3b"),
    ("zip.mjs", "@zip.js/zip.js@2.8.11/index.min.js",
     "044e7124b5aecd4e9ddf95af5dc43c9bf6939b608da9b212ba9fe757b8d97545"),
)


def replace_once(text, old, new):
    if text.count(old) != 1:
        raise ValueError(f"Unexpected upstream source around {old[:80]!r}")
    return text.replace(old, new)


def adapt_terminal(directory):
    index = directory / "index.html"
    html = index.read_text()
    html = re.sub(r"<script>\s*window\.onerror=.*?</script>\s*", "", html, count=1, flags=re.S)
    for line in (
        '<script src="https://builder.puter.com/runtime.js" defer></script>',
        '<script src="https://js.puter.com/v2/"></script>',
        '<link rel="modulepreload" href="https://cdn.jsdelivr.net/pyodide/v314.0.7/full/pyodide.mjs" crossorigin />',
        '<link rel="preconnect" href="https://fonts.googleapis.com" />',
        '<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600&family=JetBrains+Mono:wght@400;500;700&display=swap" rel="stylesheet" />',
    ):
        html = replace_once(html, line, "")
    html = replace_once(html, 'src="https://cdn.tailwindcss.com"', 'src="../vendor/tailwind.js"')
    index.write_text(html)

    app = directory / "app.js"
    app.write_text('import {desktopSSO} from "./pacfs-bridge.mjs";\n' + replace_once(
        replace_once(app.read_text(), "https://cdn.jsdelivr.net/npm/lucide@latest/+esm", "../vendor/lucide.mjs"),
        "Object.assign(rpcHandlers, sso.handlers);",
        "Object.assign(rpcHandlers, desktopSSO(sso.handlers));",
    ))

    engine = directory / "engine.js"
    text = ('import {connectDesktop, disconnectDesktop, reportDesktopProjection} from "./pacfs-bridge.mjs";\n'
            + engine.read_text())
    text = replace_once(text, "    w.onmessage = (e) => this._onMessage(e.data);", """    w.onmessage = ({data}) => {
      if (data.type === 'pacfs:projection-mode') {
        if (this.worker === w) reportDesktopProjection(data.mode);
      } else this._onMessage(data);
    };""")
    original = "    w.postMessage({ type: 'init', interrupt: this.interrupt, stdin: this.stdin, drawn: drawnBuf, cols: this.size[0], rows: this.size[1] });"
    text = replace_once(text, original, """    const init = { type: 'init', interrupt: this.interrupt, stdin: this.stdin,
      drawn: drawnBuf, cols: this.size[0], rows: this.size[1] };
    connectDesktop().then(details => {
      if (this.worker !== w) {
        details?.port.close();
        details?.directPort?.close();
        return;
      }
      const ports = details ? [details.port, details.directPort].filter(Boolean) : [];
      w.postMessage({...init, pacfs: details}, ports);
    }).catch(error => {
      if (this.worker === w) this.h.onFatal?.(error.message);
    });""")
    text = replace_once(text, "  stop() {", "  stop() {\n    if (this.worker) disconnectDesktop();")
    engine.write_text(text)

    worker = directory / "py-worker.js"
    text = replace_once(worker.read_text(),
                        "import { loadPyodide } from 'https://cdn.jsdelivr.net/pyodide/v314.0.7/full/pyodide.mjs';",
                        'import {mountProjection} from "../../../pacfs/browser/projection.mjs";\n'
                        'import {Peer} from "../../../pacfs/browser/rpc.mjs";\n'
                        'import {installWheel} from "../../../pacfs/browser/wheel.mjs";')
    text = replace_once(text, "    py = await loadPyodide({", """    const {loadPyodide} = await import(
      m.pacfs?.pyodideURL ?? 'https://cdn.jsdelivr.net/pyodide/v314.0.7/full/pyodide.mjs');
    py = await loadPyodide({""")
    text = replace_once(text, "    const ns = py.toPy({});", """    if (m.pacfs) {
      self.postMessage({type:'status', text:'Connecting /virtual…'});
      await installWheel(py, m.pacfs.wheelURL);
      if (m.pacfs.directPort) host.pacfs_vfs_peer = new Peer(m.pacfs.directPort);
      const projection = await mountProjection(py, m.pacfs.port, '/virtual');
      self.postMessage({type:'pacfs:projection-mode', mode: projection.mode});
    }
    const ns = py.toPy({});""")
    text = replace_once(text, "const host = {", """let cooperativeInterrupt = false;
const host = {
  set_cooperative_interrupt(enabled) {
    const previous = cooperativeInterrupt;
    cooperativeInterrupt = Boolean(enabled);
    if (interruptBuf && cooperativeInterrupt !== previous) {
      // Let the benchmark handle Stop at a checkpoint, even while a promise is resolving.
      interruptBuf[0] = 0;
      py.setInterruptBuffer(cooperativeInterrupt ? undefined : interruptBuf);
    }
    if (!cooperativeInterrupt) pendingInterrupt = false;
    return previous;
  },""")
    text = replace_once(text, "      if (api) { try { api.interrupt(); } catch {} }",
                        "      if (api && !cooperativeInterrupt) { try { api.interrupt(); } catch {} }")
    worker.write_text(text)

    repl = directory / "repl.py"
    repl.write_text(replace_once(repl.read_text(), '''        with open(p, encoding="utf-8") as fh:
            code = _compile(p, fh.read())
        ns, argv, paths = _fresh_ns(p), [p, *args], _file_paths(p)''', '''        script = p
        zipped = p.lower().endswith(".zip")
        if zipped:
            with zipfile.ZipFile(p) as archive:
                # PyTerm can execute a top-level await entry point in a standard zipapp.
                entry = "__pyterm__.py" if "__pyterm__.py" in archive.namelist() else "__main__.py"
                script = p + "/" + entry
                try:
                    source = archive.read(entry).decode("utf-8-sig")
                except KeyError:
                    raise ValueError(f"{p} does not contain __main__.py") from None
        else:
            with open(p, encoding="utf-8") as fh:
                source = fh.read()
        code = _compile(script, source)
        ns, argv, paths = _fresh_ns(script), [p, *args], _file_paths(p)
        if zipped:
            paths.insert(0, p)'''))
    shutil.copyfile(HERE / "terminal-bridge.mjs", directory / "pacfs-bridge.mjs")
    shutil.copyfile(HERE / "sso.json", directory / "sso.json")


def git(directory, *args):
    return subprocess.check_output(["git", "-C", str(directory), *args], text=True).strip()


def stage_checkout(staging, name, revision, checkout):
    if git(checkout, "rev-parse", "HEAD") != revision or git(checkout, "status", "--porcelain"):
        raise ValueError(f"Provide a clean {name} checkout at commit {revision}")
    target = staging / name
    for relative in git(checkout, "ls-files").splitlines():
        item = target / relative
        item.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(checkout / relative, item)
    return target


def stage_terminal(staging, checkout):
    if checkout is not None:
        return stage_checkout(staging, "pyterm", TERMINAL_REF, checkout)
    with urlopen(TERMINAL_ARCHIVE_URL, timeout=30) as response:
        data = response.read()
    if sha256(data).hexdigest() != TERMINAL_ARCHIVE_SHA256:
        raise ValueError("Checksum mismatch for the PyTerm archive")
    with ZipFile(BytesIO(data)) as archive:
        archive.extractall(staging)
    return staging / ("pyscript-python-terminal-" + TERMINAL_REF)


def adapt_mandelbrot(directory):
    index = directory / "index.html"
    html = index.read_text(encoding="utf-8")
    html = re.sub(r"<script>\s*window\.onerror=.*?</script>\s*", "", html, count=1, flags=re.S)
    html = re.sub(r"\s*<!-- puter-pwa: generated, do not edit -->.*?<!-- /puter-pwa -->", "", html, count=1, flags=re.S)
    html = re.sub(r'\s*<div id="authBox".*?</div>', "", html, count=1, flags=re.S)
    for line in (
        '<script src="https://builder.puter.com/runtime.js" defer></script>',
        '<script src="https://js.puter.com/v2/"></script>',
    ):
        html = replace_once(html, line, "")
    html = replace_once(html, 'src="https://cdn.tailwindcss.com"', 'src="../vendor/tailwind.js"')
    index.write_text(html.replace("Save to Pictures", "Save PNG as…"), encoding="utf-8")

    app = directory / "js" / "main.js"
    script = replace_once(app.read_text(encoding="utf-8"),
                          "https://cdn.jsdelivr.net/npm/lucide@latest/+esm", "../../vendor/lucide.mjs")
    start = script.index("let saving = false;")
    end = script.index("/* ------------------------------------------------------------------ resize & animation */", start)
    script = script[:start] + (HERE / "mandelbrot-save.js").read_text(encoding="utf-8") + "\n" + script[end:]
    script = replace_once(script,
                          "if (window.puter) updateAuth(); else $('authText').textContent = 'Cloud storage unavailable';",
                          "")
    app.write_text(script, encoding="utf-8")


def build_wheel(staging):
    subprocess.run(
        [sys.executable, "-m", "pip", "--no-input", "wheel", "--no-deps", ".", "-w", str(staging)],
        cwd=PROJECT, check=True,
    )
    wheel, = staging.glob("pacfs-*.whl")
    with ZipFile(wheel) as archive:
        if archive.testzip() is not None or "pacfs/service/browser.py" not in archive.namelist():
            raise ValueError(f"{wheel.name} is not a valid pacfs desktop wheel")
    return wheel


def publish_file(path, data):
    # The HTTP server may be running while prepare updates previously generated assets.
    with NamedTemporaryFile(dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            file.write(data)
            file.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def prepare(output, checkout=None, mandelbrot_checkout=None):
    with TemporaryDirectory(prefix="pacfs-desktop-") as temp:
        staging = Path(temp)
        terminal = stage_terminal(staging, checkout)
        adapt_terminal(terminal)
        mandelbrot = None
        if mandelbrot_checkout is not None:
            mandelbrot = stage_checkout(staging, "mandelbrot", MANDELBROT_REF, mandelbrot_checkout)
            adapt_mandelbrot(mandelbrot)

        vendor = staging / "vendor"
        vendor.mkdir()
        for filename, path, digest in ASSETS:
            with urlopen(CDN + path, timeout=30) as response:
                data = response.read()
            if sha256(data).hexdigest() != digest:
                raise ValueError(f"Checksum mismatch for {filename}")
            (vendor / filename).write_bytes(data)

        wheel = build_wheel(staging)
        benchmark = staging / "vfs-speed.zip"
        with ZipFile(benchmark, "w", compression=ZIP_DEFLATED) as archive:
            archive.write(HERE / "vfs_speed.py", "vfs_speed.py")
            archive.writestr("__main__.py", "from vfs_speed import main\n\nraise SystemExit(main())\n")
            archive.writestr("__pyterm__.py",
                             "from vfs_speed import async_main\n\nraise SystemExit(await async_main())\n")
        shutil.copytree(terminal, output / "pyterm", dirs_exist_ok=True)
        if mandelbrot is not None:
            shutil.copytree(mandelbrot, output / "mandelbrot", dirs_exist_ok=True)
        shutil.copytree(vendor, output / "vendor", dirs_exist_ok=True)
        publish_file(output.parent / wheel.name, wheel.read_bytes())
        publish_file(output / benchmark.name, benchmark.read_bytes())
        build = {"wheel": "../" + wheel.name, "mandelbrot": (output / "mandelbrot" / "index.html").is_file()}
        publish_file(output / "build.json", (json.dumps(build) + "\n").encode())
        return wheel.name


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--terminal-checkout", type=Path, help="Reuse a clean checkout of the pinned PyTerm revision")
    parser.add_argument("--mandelbrot-checkout", type=Path, help="Include Mandelbrot Explorer from a clean local checkout")
    args = parser.parse_args()
    output = PROJECT / "dist" / "desktop"
    wheel = prepare(output, args.terminal_checkout, args.mandelbrot_checkout)
    print(f"PyTerm {TERMINAL_REF[:7]} ready in {output.relative_to(PROJECT)}")
    if (output / "mandelbrot" / "index.html").is_file():
        print(f"Mandelbrot Explorer ready in {output.relative_to(PROJECT) / 'mandelbrot'}")
    else:
        print("Optional app: use --mandelbrot-checkout to include Mandelbrot Explorer")
    print(f"pacfs wheel ready in dist/{wheel}")
    print("VFS Speed for PyTerm ready in dist/desktop/vfs-speed.zip")


if __name__ == "__main__":
    main()
