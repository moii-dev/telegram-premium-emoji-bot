"""Runtime inventory gate; complements CVE scanning with independently verified version floors."""
import ctypes
import importlib.util
import subprocess
from pathlib import Path


def image_policy():
    assert 'ID=wolfi' in Path('/etc/os-release').read_text()
    installed = {}
    for block in Path('/lib/apk/db/installed').read_text().split('\n\n'):
        fields = dict(line.split(':', 1) for line in block.splitlines() if ':' in line)
        if 'P' in fields:
            installed[fields['P']] = fields['V']
    for name, minimum in {'python-3.12': '3.12.15-r6', 'ffmpeg-9.0': '9.0.2-r6',
                          'libxml2-16': '2.15.4-r0'}.items():
        comparison = subprocess.check_output(['apk', 'version', '-t', installed[name], minimum], text=True)
        assert comparison.strip() in ('>', '='), (name, installed[name], minimum)
    assert not {'gcc', 'g++', 'build-base', 'make', 'nasm', 'curl', 'gnupg', 'py3.12-pip'}.intersection(installed)
    assert importlib.util.find_spec('pip') is None
    # Verify the loaded .so, not just the metapackage/version label.
    xml = ctypes.CDLL('libxml2.so.16')
    xml_version = ctypes.c_char_p.in_dll(xml, 'xmlParserVersion').value
    assert xml_version and int(xml_version.split(b'-', 1)[0]) >= 21504, xml_version
    print('Image policy OK: patched native libraries, no build tools or pip')


if __name__ == '__main__':
    image_policy()
