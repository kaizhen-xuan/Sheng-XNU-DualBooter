#!/usr/bin/env python3
"""Automatic login for the sheng macOS runtime addon, with an on-screen status banner.

Path rules of the sheng macOS kernel (profiles/os/macos-27.3-26C5035r/patches/xnu-12377/
macos-gpu-bundles.patch, lines 92-104):

    GPUBundles/<x>  -> Data volume /Library/GPUBundles/<x>
    Library/<x>     -> Data volume /Library/<x>
    anything else   -> /private/var/ngpu/<x>   (parents created by the kernel)

macOS does not mount the iPadOS "daemons/" union over /System/Library/LaunchDaemons, and a job
in /Library/LaunchDaemons starts only after loginwindow has launched (build-boot-runtime.py,
"too late for an automatic login"). So:

The auto-login pair itself (autoLoginUser plus /private/etc/kcpassword) is owned by the Data seed:
scripts/make-macos-data-seed.py --auto-login writes both files (lines 268-273), and the CI now
builds that seed with --init-data. So this addon deliberately does NOT write
Library/Preferences/com.apple.loginwindow.plist any more: replacing that plist would drop whatever
keys loginwindow saved and could mask a working seed. It only:

  * runs a LaunchDaemon that merges (never replaces) the loginwindow preferences with defaults,
    keeps the panel awake, and restarts loginwindow if the console still is not ours;
  * reports every step through LoginwindowText, which the login window shows on screen -- that
    works with no keyboard, no SSH and no log access.

LoginwindowText values (bottom of the login window, may wrap):

    UNIXNU S2 etc=<state> kcp=<state>   daemon ran; etc/kcp tell what happened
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
BANNER_BUILD = 'UNIXNU S1 prefs armed'
LEGACY = {
    'daemons/org.unixnu.autologin.plist',
    'daemons/org.unixnu.desktop-awake.plist',
    'daemons/org.unixnu.graphics-log.plist',
    'autologin/user',
    'autologin/kcpassword',
    'autologin/install.sh',
    'Library/LaunchDaemons/org.unixnu.graphics-log.plist',
    # 上一版用 caffeinate 把屏幕钉亮（功耗高），这一版不再装它，并顺手剔除镜像里的旧副本
    'Library/LaunchDaemons/org.unixnu.desktop-awake.plist',
    'daemons/org.unixnu.desktop-awake.plist',
    # The loginwindow preferences belong to the Data seed (--auto-login); drop any copy this
    # addon used to carry so it can never overwrite what seed wrote.
    'Library/Preferences/com.apple.loginwindow.plist',
}

# Deliberately no "set -e": every step reports, nothing aborts the chain silently.
INSTALLER = '''#!/bin/sh
set -u
base='@BASE@'
log=/Users/Shared/unixnu-test
/bin/mkdir -p "$log" 2>/dev/null
exec >>"$log/daemon.log" 2>&1
/bin/date -u
/bin/echo "boot=$(/usr/sbin/sysctl -n kern.bootsessionuuid)"
user=$(/bin/cat "$base/user" 2>/dev/null || /bin/echo unixnu)
/bin/echo "user=$user"

# 1. can /private/etc take a file at all?
writable() { ( : > /private/etc/.unixnu-write-test ) 2>/dev/null && /bin/rm -f /private/etc/.unixnu-write-test; }
etc=ro
writable && etc=rw
if [ "$etc" = ro ]; then
    /sbin/mount -u -w / 2>&1 | /usr/bin/head -2
    writable && etc=rw-remount
fi
/bin/echo "etc=$etc"

# 2. install the auto-login password file
kcp=absent
if [ -f /private/etc/kcpassword ] && /usr/bin/cmp -s "$base/kcpassword" /private/etc/kcpassword; then
    kcp=same
else
    if /usr/bin/install -o root -g wheel -m 600 "$base/kcpassword" /private/etc/kcpassword 2>&1; then
        if /usr/bin/cmp -s "$base/kcpassword" /private/etc/kcpassword; then kcp=written; else kcp=differs; fi
    else
        kcp=FAILED
    fi
fi
/bin/echo "kcpassword=$kcp"

# 3. re-assert the preferences (they are already in the Data volume at build time)
/usr/bin/defaults write /Library/Preferences/com.apple.loginwindow autoLoginUser -string "$user"
/usr/bin/defaults write /Library/Preferences/com.apple.loginwindow autoLoginUserScreenLocked -bool false

# 4. 省电 + 免密：屏幕照常熄灭（5 分钟），但唤醒不要求密码。
#    不再用 caffeinate 把屏幕钉亮——那是上一版功耗高的原因。
/usr/bin/pmset -a displaysleep 5 sleep 0 disksleep 0 2>&1
/usr/bin/defaults write /Library/Preferences/com.apple.screensaver askForPassword -int 0
/usr/bin/defaults write /Library/Preferences/com.apple.screensaver askForPasswordDelay -int 0
/usr/bin/sudo -H -u "$user" /usr/bin/defaults -currentHost write com.apple.screensaver idleTime -int 300 2>&1
/usr/bin/sudo -H -u "$user" /usr/bin/defaults -currentHost write com.apple.screensaver askForPassword -int 0 2>&1
/usr/bin/sudo -H -u "$user" /usr/bin/defaults -currentHost write com.apple.screensaver askForPasswordDelay -int 0 2>&1
/usr/bin/echo "askForPassword=$(/usr/bin/defaults -currentHost read com.apple.screensaver askForPassword 2>&1)"

# 5. 只写一条状态到登录窗口底部，不重启 loginwindow（避免打断已经成功的自动登录）
banner="UNIXNU S3 etc=$etc kcp=$kcp nosleep=0 nopass=1"
/usr/bin/defaults write /Library/Preferences/com.apple.loginwindow LoginwindowText -string "$banner"
/bin/echo "banner=$banner"
/usr/bin/logger -t UniXNUAutoLogin "$banner"
/bin/ps -axo pid,ppid,user,etime,comm | /usr/bin/awk 'NR == 1 || /loginwindow|WindowServer|Finder|Dock|caffeinate/'
/bin/echo "---- end ----"
/bin/sleep 30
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

    job = dict(Label='org.unixnu.autologin', RunAtLoad=True,
               ProgramArguments=['/bin/sh', HELPER_PREFIX + 'install.sh'],
               StandardOutPath='/private/var/log/unixnu-autologin.log',
               StandardErrorPath='/private/var/log/unixnu-autologin.log')
    awake = None  # 不再安装 caffeinate 常亮守护（功耗高）
    additions = [(ADDON_HELPER + 'user', 0o644, (args.user + '\n').encode()),
                 (ADDON_HELPER + 'kcpassword', 0o600, encoded),
                 (ADDON_HELPER + 'install.sh', 0o755, INSTALLER.replace('@BASE@', HELPER_PREFIX.rstrip('/')).encode()),
                 (JOB_PATH, 0o644, plistlib.dumps(job, fmt=plistlib.FMT_XML))]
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
