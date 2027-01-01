#!/usr/bin/env python3
"""Add administrator-selected automatic login to a macOS runtime addon (sheng macOS layout).

Path rules of the sheng macOS kernel (profiles/os/macos-27.3-26C5035r/patches/xnu-12377/
macos-gpu-bundles.patch):

    GPUBundles/<x>  -> Data volume /Library/GPUBundles/<x>
    Library/<x>     -> Data volume /Library/<x>
    anything else   -> /private/var/ngpu/<x>   (parents created by the kernel)

The iPadOS "daemons/" union mount over /System/Library/LaunchDaemons is NOT mounted on macOS,
and a job in /Library/LaunchDaemons starts only after loginwindow has launched — too late to
turn on automatic login. So the loginwindow preferences are written into the Data volume
directly (Library/Preferences/...), which is in place before launchd starts; the daemon below
is a repair step for /etc/kcpassword and the power/screensaver settings.
"""
import argparse
import importlib.util
import os
import plistlib
import re
import sys
from pathlib import Path

HELPER_PREFIX = '/private/var/ngpu/autologin/'
ADDON_HELPER = 'autologin/'
LOGINWINDOW_PATH = 'Library/Preferences/com.apple.loginwindow.plist'
JOB_PATH = 'Library/LaunchDaemons/org.unixnu.autologin.plist'
AWAKE_PATH = 'Library/LaunchDaemons/org.unixnu.desktop-awake.plist'
LEGACY = {
    'daemons/org.unixnu.autologin.plist',
    'daemons/org.unixnu.desktop-awake.plist',
    'daemons/org.unixnu.graphics-log.plist',
    'autologin/user',
    'autologin/kcpassword',
    'autologin/install.sh',
    'Library/LaunchDaemons/org.unixnu.graphics-log.plist',
}

# Repair / verification step: runs from /Library/LaunchDaemons once launchd is up.
INSTALLER = '''#!/bin/sh
set -u
base='@BASE@'
exec >>/Users/Shared/unixnu-test/daemon.log 2>&1
/bin/mkdir -p /Users/Shared/unixnu-test
/bin/date -u
/usr/sbin/sysctl -n kern.bootsessionuuid
user=$(/bin/cat "$base/user")
/usr/bin/id "$user" >/dev/null || /usr/bin/logger -t UniXNUAutoLogin "unknown user $user"
/usr/bin/pmset -a displaysleep 0 sleep 0 || /usr/bin/logger -t UniXNUAutoLogin 'pmset failed'
/usr/bin/sudo -H -u "$user" /usr/bin/defaults -currentHost write com.apple.screensaver idleTime -int 0 || /usr/bin/logger -t UniXNUAutoLogin 'screensaver preference failed'
current=$(/usr/bin/defaults read /Library/Preferences/com.apple.loginwindow autoLoginUser 2>/dev/null || :)
[ "$current" = "$user" ] && /usr/bin/logger -t UniXNUAutoLogin "autoLoginUser already $user"
locked=$(/usr/bin/defaults read /Library/Preferences/com.apple.loginwindow autoLoginUserScreenLocked 2>/dev/null || :)
[ "$locked" = 0 ] && /usr/bin/logger -t UniXNUAutoLogin 'autoLoginUserScreenLocked already false'
need=0
if [ ! -f /private/etc/kcpassword ] || ! /usr/bin/cmp -s "$base/kcpassword" /private/etc/kcpassword; then
    if /usr/bin/install -o root -g wheel -m 600 "$base/kcpassword" /private/etc/kcpassword; then
        /usr/bin/logger -t UniXNUAutoLogin 'kcpassword installed'
    else
        /usr/bin/logger -t UniXNUAutoLogin 'kcpassword install FAILED'
    fi
fi
/bin/echo "state: autoLoginUser=$current locked=$locked"
/usr/bin/pmset -g custom || :
/sbin/ifconfig || :
/usr/bin/stat -f '%Su %u' /dev/console
/bin/ps -axo pid,ppid,user,etime,comm | /usr/bin/awk 'NR == 1 || /loginwindow|WindowServer|Finder|Dock|caffeinate/'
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
    codec = codec_module()
    original = codec.read(args.input)

    # The loginwindow preferences file already in the addon (if any) is merged, not replaced.
    existing = {name for name, _, _ in original}
    loginwindow = {}
    if LOGINWINDOW_PATH in existing:
        loginwindow = plistlib.loads(dict((n, d) for n, _, d in original)[LOGINWINDOW_PATH])
    loginwindow.setdefault('autoLoginUser', args.user)
    loginwindow['autoLoginUser'] = args.user
    loginwindow['autoLoginUserScreenLocked'] = False

    job = dict(Label='org.unixnu.autologin', RunAtLoad=True,
               ProgramArguments=['/bin/sh', HELPER_PREFIX + 'install.sh'],
               StandardOutPath='/private/var/log/unixnu-autologin.log',
               StandardErrorPath='/private/var/log/unixnu-autologin.log')
    awake = dict(Label='org.unixnu.desktop-awake', RunAtLoad=True, KeepAlive=True,
                 ProgramArguments=['/usr/bin/caffeinate', '-d', '-i', '-s'])
    additions = [(LOGINWINDOW_PATH, 0o644, plistlib.dumps(loginwindow, fmt=plistlib.FMT_BINARY)),
                 (ADDON_HELPER + 'user', 0o644, (args.user + '\n').encode()),
                 (ADDON_HELPER + 'kcpassword', 0o600, encoded),
                 (ADDON_HELPER + 'install.sh', 0o755, INSTALLER.replace('@BASE@', HELPER_PREFIX.rstrip('/')).encode()),
                 (JOB_PATH, 0o644, plistlib.dumps(job, fmt=plistlib.FMT_XML)),
                 (AWAKE_PATH, 0o644, plistlib.dumps(awake, fmt=plistlib.FMT_XML))]
    names = {name for name, _, _ in additions} | LEGACY
    files = [entry for entry in original if entry[0] not in names] + additions
    os.umask(0o077)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    codec.write(args.output, files)
    print(f'{args.output}: automatic login for {args.user}')
    for name, mode, data in additions:
        print(f'  {mode:o} {len(data):>7} {name}')


if __name__ == '__main__':
    main()
