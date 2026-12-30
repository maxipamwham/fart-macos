"""Build a local development .app linked to this checkout and Python environment."""
from pathlib import Path
import plistlib
import subprocess
import sys
import tempfile


def install_icon(contents, info):
    """Generate the standard and Retina icon sizes before signing the bundle."""
    source = Path(__file__).resolve().parents[1] / "docs/branding/app-icon.png"
    target = contents / "Resources/Quill.icns"
    target.parent.mkdir(parents=True, exist_ok=True)
    from PIL import Image
    with Image.open(source) as image:
        image.convert("RGBA").save(target, format="ICNS")
    info["CFBundleIconFile"] = target.name


def build():
    source = Path(__file__).resolve().parent
    name = "File Archive Research Tool"
    bundle = source.parent / "build" / (name + ".app")
    contents = bundle / "Contents"
    binary = contents / "MacOS/Launcher"
    binary.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as cache:
        slices = []
        for cpu in ("arm64", "x86_64"):
            output = str(Path(cache) / cpu)
            subprocess.run(["xcrun", "swiftc", "-module-cache-path", cache,
                            "-target", cpu + "-apple-macosx11.0",
                            str(source / "Launcher.swift"), "-o", output], check=True)
            slices.append(output)
        subprocess.run(["xcrun", "lipo", "-create", *slices, "-output", str(binary)], check=True)
    info = dict(CFBundleExecutable="Launcher", CFBundleName=name,
                CFBundleIdentifier="local.fart.archive.development", CFBundlePackageType="APPL",
                CFBundleVersion="1", CFBundleShortVersionString="0.1",
                NSPrincipalClass="NSApplication", NSHighResolutionCapable=True,
                DevelopmentPython=sys.executable, DevelopmentHelper=str(source / "launcher.py"))
    install_icon(contents, info)
    (contents / "Info.plist").write_bytes(plistlib.dumps(info))
    subprocess.run(["codesign", "--force", "--sign", "-", str(bundle)], check=True)
    subprocess.run(["codesign", "--verify", "--strict", str(bundle)], check=True)
    print(bundle)


if __name__ == "__main__":
    build()
