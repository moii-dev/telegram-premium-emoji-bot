"""Reproduce the complete baseline-to-release CVE inventory from saved scanner evidence."""
import csv
import json
from collections import Counter
from pathlib import Path


def load(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def main():
    root = Path('reports/cicd')
    baseline = load(root / 'trivy-image.json')
    original = load(root / 'baseline-packages.json')
    release = load(root / 'release-packages.json')
    tracker = load(root / 'debian-source-tracker.json')
    final_scan = load(root / 'trivy-release-all.json')
    old_packages = {r[0].split(':')[0]: r for r in
                    (line.split('\t') for line in original['packages'].splitlines())}
    sources = {}
    for package in release['packages']:
        source = package['source']
        if source.startswith('ffmpeg-'):
            source = 'ffmpeg'
        sources.setdefault(source, set()).add(package['version'])
    final_ids = {v['VulnerabilityID'] for r in final_scan['Results'] for v in r.get('Vulnerabilities', [])}
    findings = [v for r in baseline['Results'] for v in r.get('Vulnerabilities', [])]
    usage = {
        'ffmpeg': 'media decoding, GIF conversion, VP9 encoding; required',
        'libxml2': 'indirect FFmpeg demuxer dependency; no direct XML input in bot',
        'util-linux': 'base utilities and mount/UUID libraries; no mount/nsenter calls in bot',
        'ncurses': 'base/Python readline terminal support; not media processing',
        'libx11': 'FFmpeg desktop dependency; bot has no display',
        'libxrender': 'FFmpeg font/display dependency; no direct use',
        'acl': 'base file tools/passwd dependency; no direct use',
        'cjson': 'FFmpeg librist network dependency; not used by file/pipe-only media commands',
        'libsndfile': 'FFmpeg PulseAudio dependency; output is audio-free',
        'systemd': 'base/FFmpeg device dependencies; no init daemon in app container',
        'tiff': 'FFmpeg GTK/image dependency; bot decodes static images using Pillow wheel',
        'perl': 'base OS tool; no direct use',
    }
    fields = ['package', 'source', 'cve', 'severity_before', 'version_before', 'application_use',
              'fixed_in_original_debian_stable', 'fixed_in_debian_sid_reference', 'source_versions_after',
              'decision', 'still_reported', 'reference']
    destination = Path('docs/IMAGE_VULNERABILITIES.csv')
    with destination.open('w', encoding='utf-8', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for finding in findings:
            source = old_packages[finding['PkgName']][2]
            versions = ', '.join(sorted(sources.get(source, set())))
            sid = tracker.get(source, {}).get(finding['VulnerabilityID'], {}).get('releases', {}).get('sid', {})
            writer.writerow({
                'package': finding['PkgName'], 'source': source, 'cve': finding['VulnerabilityID'],
                'severity_before': finding['Severity'], 'version_before': finding['InstalledVersion'],
                'application_use': usage[source],
                'fixed_in_original_debian_stable': finding.get('FixedVersion', 'not available'),
                'fixed_in_debian_sid_reference': sid.get('fixed_version', 'not available'),
                'source_versions_after': versions or 'not installed',
                'decision': 'updated signed source package' if versions else 'removed unused source package',
                'still_reported': finding['VulnerabilityID'] in final_ids,
                'reference': 'https://security-tracker.debian.org/tracker/' + finding['VulnerabilityID'],
            })
    counts = Counter(old_packages[v['PkgName']][2] for v in findings)
    print(f'{len(findings)} findings, {len({v["VulnerabilityID"] for v in findings})} unique CVEs -> {destination}')
    print(dict(counts))
    print('Original findings by removed source:', sum(n for source, n in counts.items() if source not in sources))


if __name__ == '__main__':
    main()
