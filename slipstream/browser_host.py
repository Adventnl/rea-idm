"""Install and run the browser native messaging bridge."""

from base64 import b64decode
from hashlib import sha256
from pathlib import Path
from struct import pack, unpack
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener
import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys

HOST = "com.slipstream.downloads"
EXTENSION_DIR = Path(__file__).with_name("browser")
LIMIT = 1024 * 1024
BROWSERS = {
    "chrome": ("Google/Chrome", r"Google\Chrome", "google-chrome"),
    "edge": ("Microsoft Edge", r"Microsoft\Edge", "microsoft-edge"),
    "firefox": ("Mozilla", "Mozilla", "mozilla"),
    "chromium": ("Chromium", "Chromium", "chromium"),
    "opera": ("com.operasoftware.Opera", r"Opera Software\Opera Stable", "opera"),
}


def write_json(path, value):
    temp = path.with_suffix(".tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(value, stream, indent=2)
    temp.replace(path)


def install(directory, browser, register=True):
    if browser == "safari":
        if sys.platform != "darwin":
            raise ValueError("Safari setup requires macOS.")
        from .safari import install_safari
        return install_safari(directory, register)
    if browser not in BROWSERS:
        raise ValueError("Choose a supported browser.")
    variant = "firefox" if browser == "firefox" else "chromium"
    install_dir = directory / "Integration" / browser
    extension_dir = install_dir / "Extension"
    extension_dir.mkdir(parents=True, exist_ok=True)
    manifest = json.loads((EXTENSION_DIR / f"{variant}.json").read_text(encoding="utf-8"))
    write_json(extension_dir / "manifest.json", manifest)
    for file in ("background.js", "popup.html", "popup.js"):
        shutil.copyfile(EXTENSION_DIR / file, extension_dir / file)

    command = [sys.executable, str(Path(__file__).resolve()), str(directory)]
    host_file = install_dir / ("bridge.exe" if sys.platform == "win32" else "bridge")
    if sys.platform == "win32":
        compile_bridge(host_file, command)
    else:
        host_file.write_text("#!/bin/sh\nexec " + shlex.join(command) + "\n", encoding="utf-8")
        host_file.chmod(0o700)
    host = {"name": HOST, "description": "Slipstream Downloads", "type": "stdio", "path": str(host_file)}
    if variant == "firefox":
        host["allowed_extensions"] = [manifest["browser_specific_settings"]["gecko"]["id"]]
    else:
        digest = sha256(b64decode(manifest["key"])).hexdigest()[:32]
        extension_id = digest.translate(str.maketrans("0123456789abcdef", "abcdefghijklmnop"))
        host["allowed_origins"] = [f"chrome-extension://{extension_id}/"]
    mac, windows, linux = BROWSERS[browser]
    destination = install_dir
    if register and sys.platform == "darwin":
        destination = Path.home() / "Library" / "Application Support" / mac / "NativeMessagingHosts"
    elif register and sys.platform != "win32":
        destination = Path.home() / (".mozilla/native-messaging-hosts" if variant == "firefox"
                                     else f".config/{linux}/NativeMessagingHosts")
    destination.mkdir(parents=True, exist_ok=True)
    host_manifest = destination / f"{HOST}.json"
    write_json(host_manifest, host)
    if register and sys.platform == "win32":
        import winreg
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, rf"Software\{windows}\NativeMessagingHosts\{HOST}") as key:
            winreg.SetValueEx(key, "", 0, winreg.REG_SZ, str(host_manifest))
    return extension_dir


def compile_bridge(host, command):
    framework = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Microsoft.NET"
    candidates = [framework / folder / "v4.0.30319" / "csc.exe" for folder in ("Framework64", "Framework")]
    compiler = next((path for path in candidates if path.is_file()), None)
    if not compiler:
        raise OSError("Enable .NET Framework 4.8 to prepare the browser bridge.")
    source = host.with_suffix(".cs")
    code = (EXTENSION_DIR / "windows_bridge.cs").read_text(encoding="utf-8")
    code = code.replace("__PYTHON__", json.dumps(command[0])).replace(
        "__ARGUMENTS__", json.dumps(subprocess.list2cmdline(command[1:]))
    )
    source.write_text(code, encoding="utf-8")
    try:
        result = subprocess.run([compiler, "/nologo", "/target:winexe", f"/out:{host}", str(source)],
                                capture_output=True, timeout=25)
    except subprocess.TimeoutExpired as error:
        raise OSError("Building the browser bridge timed out.") from error
    finally:
        source.unlink(missing_ok=True)
    if result.returncode:
        raise OSError("Windows could not build the local browser bridge.")


def forward(directory, message):
    if not isinstance(message, dict) or not isinstance(message.get("entries"), list):
        raise ValueError("Send a list of downloads.")
    try:
        runtime = json.loads((directory / "browser.json").read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        raise ValueError("Start Slipstream and try again.") from error
    port = runtime["port"]
    if type(port) is not int or not 0 < port <= 65535:
        raise ValueError("Restart Slipstream to reconnect.")
    request = Request(f"http://127.0.0.1:{port}/api/browser", data=json.dumps(message).encode(),
                      headers={"Content-Type": "application/json", "X-Slipstream-Key": runtime["token"]})
    try:
        with build_opener(ProxyHandler({})).open(request, timeout=8) as response:
            return json.load(response)
    except HTTPError as error:
        with error:
            return json.load(error)
    except URLError as error:
        raise ValueError("Start Slipstream and try again.") from error


def serve(directory):
    stream = sys.stdin.buffer
    while prefix := stream.read(4):
        if len(prefix) != 4:
            return
        length, = unpack("=I", prefix)
        if not 0 < length <= LIMIT:
            return
        try:
            reply = forward(directory, json.loads(stream.read(length)))
        except (OSError, ValueError, KeyError) as error:
            reply = {"error": str(error)}
        body = json.dumps(reply).encode()
        sys.stdout.buffer.write(pack("=I", len(body)) + body)
        sys.stdout.buffer.flush()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("data_dir", type=Path)
    args = parser.parse_args()
    serve(args.data_dir)
