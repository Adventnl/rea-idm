"""Build and sign the local macOS Safari extension and its containing app."""

from pathlib import Path
from platform import machine
from tempfile import TemporaryDirectory
from threading import Lock
import plistlib
import shutil
import subprocess

BUNDLE = "com.slipstream.downloads.safari"
RESOURCES = Path(__file__).with_name("browser")
BUILD_LOCK = Lock()


def run(command):
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=75)
    except subprocess.TimeoutExpired as error:
        raise OSError("Preparing Safari took too long. Try again.") from error
    if result.returncode:
        raise OSError(result.stderr.strip() or "Could not prepare the Safari extension.")


def write_plist(path, data):
    with path.open("wb") as output:
        plistlib.dump(data, output)


def bundle(path, identifier, package_type, executable, **fields):
    contents = path / "Contents"
    (contents / "MacOS").mkdir(parents=True)
    write_plist(contents / "Info.plist", {
        "CFBundleIdentifier": identifier, "CFBundleDisplayName": "Slipstream",
        "CFBundleName": "Slipstream", "CFBundleInfoDictionaryVersion": "6.0",
        "CFBundleShortVersionString": "1.0", "CFBundleVersion": "1",
        "CFBundlePackageType": package_type, "CFBundleExecutable": executable,
        "LSMinimumSystemVersion": "13.0", **fields,
    })
    return contents


def install_safari(directory, register=True):
    if not shutil.which("swiftc"):
        raise OSError("Install the Xcode Command Line Tools to prepare Safari.")
    destination = directory / "Integration" / "safari"
    destination.mkdir(parents=True, exist_ok=True)
    with BUILD_LOCK, TemporaryDirectory(dir=destination) as temp:
        app = Path(temp) / "Slipstream Safari.app"
        app_contents = bundle(app, BUNDLE, "APPL", "SlipstreamSafari", LSUIElement=True)
        extension = app_contents / "PlugIns" / "Slipstream.appex"
        runtime = str(directory / "browser.json")
        extension_contents = bundle(
            extension, BUNDLE + ".extension", "XPC!", "SlipstreamExtension",
            SlipstreamRuntime=runtime,
            NSAppTransportSecurity={"NSExceptionDomains": {
                "127.0.0.1": {"NSExceptionAllowsInsecureHTTPLoads": True},
            }},
            NSExtension={
                "NSExtensionPointIdentifier": "com.apple.Safari.web-extension",
                "NSExtensionPrincipalClass": "SlipstreamSafariBridge",
            },
        )
        resources = extension_contents / "Resources"
        resources.mkdir()
        shutil.copyfile(RESOURCES / "safari.json", resources / "manifest.json")
        for filename in ("background.js", "popup.html", "popup.js", "safari_capture.js"):
            shutil.copyfile(RESOURCES / filename, resources / filename)
        app_binary = app_contents / "MacOS" / "SlipstreamSafari"
        extension_binary = extension_contents / "MacOS" / "SlipstreamExtension"
        # Both targets use the same deployment target even with a newer SDK.
        arch = machine()
        compiler = ["swiftc", "-target", f"{arch}-apple-macos13.0"]
        run([*compiler, str(RESOURCES / "SafariApp.swift"), "-o", str(app_binary)])
        run([*compiler, "-application-extension", "-parse-as-library", "-Xlinker", "-e", "-Xlinker", "_NSExtensionMain",
             str(RESOURCES / "SafariBridge.swift"), "-o", str(extension_binary)])
        entitlements = Path(temp) / "entitlements.plist"
        write_plist(entitlements, {
            "com.apple.security.app-sandbox": True,
            "com.apple.security.network.client": True,
            "com.apple.security.temporary-exception.files.absolute-path.read-only": [runtime],
        })
        run(["codesign", "--force", "--sign", "-", "--entitlements", str(entitlements), str(extension)])
        run(["codesign", "--force", "--sign", "-", str(app)])
        run(["codesign", "--verify", "--deep", "--strict", str(app)])
        installed = destination / app.name
        previous = Path(temp) / "previous.app"
        if installed.exists():
            installed.replace(previous)
        try:
            app.replace(installed)
        except OSError:
            if previous.exists():
                previous.replace(installed)
            raise
    if register:
        run(["open", str(installed)])
    return installed
