#!/usr/bin/env python3
"""Add administrator-selected automatic login to a macOS runtime addon (sheng kernel layout).

The sheng xnu patch zzy-native-gpu-addon-mount.patch writes every addon entry to
/private/var/ngpu/<name> and only union-mounts two directories:

    addons/  -> /System/Library/Extensions
    daemons/ -> /System/Library/LaunchDaemons

so a launchd job must live under daemons/ and its helper files under a directory
that stays below /private/var/ngpu (here: autologin/).
"""
import argparse
import importlib.util
import os
import plistlib
import re
import sys
from pathlib import Path

SOURCE_PREFIX = '/private/var/ngpu/autologin/'
ADDON_PREFIX = 'autologin/'
JOB_PATH = 'daemons/org.unixnu.autologin.plist'
AWAKE_PATH = 'daemons/org.unixnu.desktop-awake.plist'
LEGACY = {
    'Library/LaunchDaemons/org.unixnu.autologin.plist',
    'Library/LaunchDaemons/org.unixnu.desktop-awake.plist',
    'Library/LaunchDaemons/org.unixnu.graphics-log.plist',
    'Library/Application Support/UniXNU/AutoLogin/user',
    'Library/Application Support/UniXNU/AutoLogin/kcpassword',
    'Library/Application Support/UniXNU/AutoLogin/install.sh',
    'Library/Application Support/UniXNU/AutoLogin/capture-graphics.sh',
    'Library/Application Support/UniXNU/AutoLogin/authorized-key',
}

INSTALLER = '''#!/bin/sh
set -u
base='%(base)s'
/bin/mkdir -p /Users/Shared/unixnu-test
exec >>/Users/Shared/unixnu-test/daemon.log 2>&1
/bin/date -u
/usr/sbin/sysctl -n kern.bootsessionuuid
user=$(/bin/cat "$base/user")
/usr/bin/id "$user" >/dev/null || /usr/bin/logger -t UniXNUAutoLogin "unknown user $user"
/usr/bin/pmset -a displaysleep 0 sleep 0 || /usr/bin/logger -t UniXNUAutoLogin 'pmset failed'
/usr/bin/sudo -H -u "$user" /usr/bin/defaults -currentHost write com.apple.screensaver idleTime -int 0 || /usr/bin/logger -t UniXNUAutoLogin 'screensaver preference failed'
changed=0
if [ ! -f /private/etc/kcpassword ] || ! /usr/bin/cmp -s "$base/kcpassword" /private/etc/kcpassword; then
    /usr/bin/install -o root -g wheel -m 600 "$base/kcpassword" /private/etc/kcpassword && changed=1
fi
current=$(/usr/bin/defaults read /Library/Preferences/com.apple.loginwindow autoLoginUser 2>/dev/null || :)
if [ "$current" != "$user" ]; then
    /usr/bin/defaults write /Library/Preferences/com.apple.loginwindow autoLoginUser -string "$user" && changed=1
fi
locked=$(/usr/bin/defaults read /Library/Preferences/com.apple.loginwindow autoLoginUserScreenLocked 2>/dev/null || :)
if [ "$locked" != 0 ]; then
    /usr/bin/defaults write /Library/Preferences/com.apple.loginwindow autoLoginUserScreenLocked -bool false && changed=1
fi
/usr/bin/logger -t UniXNUAutoLogin "automatic login prepared for $user changed=$changed"
/bin/echo "automatic login prepared for $user changed=$changed"
/usr/bin/pmset -g custom || :
/usr/sbin/sysadminctl -autologin status 2>&1 || :
/usr/bin/defaults read /Library/Preferences/com.apple.loginwindow 2>&1 || :
if [ "$changed" = 1 ]; then
    /usr/bin/killall -TERM loginwindow 2>/dev/null || :
fi
'''


def codec_module():
    spec = importlib.util.spec_from_file_location('addon', Path(__file__).with_name('addon-add-dir.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--user', required=True)
    parser.add_argument('--password-stdin', action='store_true', required=True,
                        help='read the existing account password from standard input')
    args = parser.parse_args()
    if not re.fullmatch(r'[a-z_][a-z0-9_-]{0,30}', args.user):
        parser.error('use a local account short name')
    if args.output.exists() or args.input.resolve() == args.output.resolve():
        parser.error('choose a new output file')
    password = sys.stdin.read().rstrip('\r\n')
    if not password or '\0' in password:
        parser.error('require a nonempty account password without NUL bytes')
    key = bytes.fromhex('7d895223d2bcddeaa3b91f')
    encoded = password.encode() + b'\0'
    encoded += bytes(-len(encoded) % 12)
    encoded = bytes(value ^ key[index % len(key)] for index, value in enumerate(encoded))
    job = dict(Label='org.unixnu.autologin', RunAtLoad=True,
               ProgramArguments=['/bin/sh', SOURCE_PREFIX + 'install.sh'],
               StandardOutPath='/private/var/log/unixnu-autologin.log',
               StandardErrorPath='/private/var/log/unixnu-autologin.log')
    awake = dict(Label='org.unixnu.desktop-awake', RunAtLoad=True, KeepAlive=True,
                 ProgramArguments=['/usr/bin/caffeinate', '-d', '-i', '-s'])
    additions = [(ADDON_PREFIX + 'user', 0o644, (args.user + '\n').encode()),
                 (ADDON_PREFIX + 'kcpassword', 0o600, encoded),
                 (ADDON_PREFIX + 'install.sh', 0o755, (INSTALLER % {'base': SOURCE_PREFIX.rstrip('/')}).encode()),
                 (JOB_PATH, 0o644, plistlib.dumps(job, fmt=plistlib.FMT_XML)),
                 (AWAKE_PATH, 0o644, plistlib.dumps(awake, fmt=plistlib.FMT_XML))]
    names = {name for name, _, _ in additions} | LEGACY
    codec = codec_module()
    files = [entry for entry in codec.read(args.input) if entry[0] not in names] + additions
    os.umask(0o077)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    codec.write(args.output, files)
    print(f'{args.output}: automatic login for {args.user} under {SOURCE_PREFIX}')
    for name, mode, data in additions:
        print(f'  {mode:o} {len(data):>7} {name}')


if __name__ == '__main__':
    main()
