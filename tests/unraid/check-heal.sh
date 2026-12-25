#!/bin/bash
# Exercises the heal-vms command of deploy/unraid/userscripts-report.php on a Linux host with php (run on Unraid):
# pipe the script in as /tmp/h.php first, then   ssh root@unraid 'bash -s' < tests/unraid/check-heal.sh
# virsh, curl and upsc are fakes under /tmp: no real VM is touched. Takes about 20 seconds.
set -u
T=/tmp/healtest; rm -rf $T; mkdir -p $T/bin
sed -e "s#^const VIRSH = .*#const VIRSH = 'bash $T/bin/virsh';#" -e "s#^const CURL = .*#const CURL = 'bash $T/bin/curl';#" \
    -e "s#^const UPSC = .*#const UPSC = 'bash $T/bin/upsc';#" -e "s#^const HEAL_CONF = .*#const HEAL_CONF = '$T/conf';#" \
    -e "s#^const HEAL_STATE = .*#const HEAL_STATE = '$T/state.json';#" -e "s#^const HEAL_LOCK = .*#const HEAL_LOCK = '$T/lock';#" \
    -e "s#^const NUT_PID = .*#const NUT_PID = '$T/nut.pid';#" -e "s#^const HEAL_DOWN = .*#const HEAL_DOWN = 1;#" \
    -e "s#^const HEAL_UP = .*#const HEAL_UP = 1;#" -e "s#^const HEAL_STEP = .*#const HEAL_STEP = 1;#" /tmp/h.php > $T/h.php
# Refuse to run unless every external command is a fake and nothing names the real ones outside those constants.
[ "$(grep -cE "^const (VIRSH|CURL|UPSC) = 'bash $T/bin/" $T/h.php)" = 3 ] && [ "$(grep -cE "^const (HEAL_|NUT_)[A-Z]+ = '$T/" $T/h.php)" = 4 ] \
  && ! grep -qE "exec\(.*'[^']*\b(virsh|curl|upsc)\b" $T/h.php || { echo "FAIL fakes not in place"; exit 1; }
# Fake VM. Files: dom (state), web (HTTP code), inside (exit code of the check in the guest), agent (guest agent answers),
# fixes (which repair makes it work again: start, services or cycle), stuck (ignores a shutdown).
cat > $T/bin/virsh <<'D'
#!/bin/bash
T=/tmp/healtest
works() { echo 200 > $T/web; echo 0 > $T/inside; touch $T/agent; }
fixes() { [ "$(cat $T/fixes)" = "$1" ] && works; }
case "$1" in
  domstate) [ -e $T/nolibvirt ] && { echo "error: failed to connect to the hypervisor"; exit 1; }; cat $T/dom;;
  start) echo start >> $T/log; [ -e $T/nostart ] && { echo "error: Cannot access storage file"; exit 1; }
     echo running > $T/dom; fixes start; [ -e $T/cycled ] && fixes cycle; exit 0;;
  shutdown) echo shutdown >> $T/log; touch $T/cycled; [ -e $T/stuck ] || echo "shut off" > $T/dom;;
  destroy) echo destroy >> $T/log; echo "shut off" > $T/dom;;
  qemu-agent-command) [ -e $T/agent ] || { echo "error: Guest agent is not responding"; exit 1; }
     case "$3" in
       *guest-exec-status*) echo "{\"return\":{\"exited\":true,\"exitcode\":$(cat $T/last)}}";;
       *"systemctl restart"*) echo services >> $T/log; fixes services; echo 0 > $T/last; echo '{"return":{"pid":7}}';;
       *guest-exec*) cat $T/inside > $T/last; echo '{"return":{"pid":7}}';;
       *) echo '{"return":{}}';;
     esac;;
esac
D
echo 'cat /tmp/healtest/web' > $T/bin/curl
echo 'case "$1" in -l) echo ups;; *) cat /tmp/healtest/ups;; esac' > $T/bin/upsc
fail=0
reset() { rm -f $T/{state.json,log,cycled,stuck,nostart,nolibvirt,nut.pid}; touch $T/agent $T/log
  echo running > $T/dom; echo 200 > $T/web; echo 0 > $T/inside; echo none > $T/fixes; echo OL > $T/ups
  printf '# test\npbs url=https://pbs:8007/ping mount=/mnt/backups services=one,two\n' > $T/conf; }
run() { SSH_ORIGINAL_COMMAND="${1:-heal-vms}" php $T/h.php; }
age() { php -r '$f="/tmp/healtest/state.json"; $s=json_decode(file_get_contents($f),true); $s["pbs"]["since"]-='$1'; file_put_contents($f,json_encode($s));'; }
expect() { if [[ "$out" =~ $2 ]]; then echo "ok   $1"; else echo "FAIL $1: ${out:0:400}"; fail=1; fi; }
is() { if [ "$2" = "$3" ]; then echo "ok   $1"; else echo "FAIL $1: got '$2', want '$3'"; fail=1; fi; }
log() { tr '\n' ' ' < $T/log; }

reset; out=$(run); expect "healthy" '"healthy":true,"problem":null'; is "healthy is left alone" "$(log)" ""
reset; rm $T/agent; out=$(run); expect "web works, guest agent silent: healthy" '"healthy":true'; is "left alone" "$(log)" ""
reset; echo "shut off" > $T/dom; echo 000 > $T/web; echo start > $T/fixes
out=$(run); expect "off: started at once" '"action":"started it","fixed":true'; is "only a start" "$(log)" "start "
reset; echo 000 > $T/web; echo services > $T/fixes
out=$(run); expect "web down: first check only waits" '"confirming":true'; is "nothing done yet" "$(log)" ""
out=$(run); expect "still too soon" '"confirming":true'; is "nothing done yet" "$(log)" ""
age 400; out=$(run); expect "confirmed: services restarted" '"action":"restarted its services","fixed":true'; is "no power cycle" "$(log)" "services "
out=$(run); expect "healthy afterwards" '"healthy":true,"problem":null'
reset; echo 000 > $T/web; run >/dev/null; echo 200 > $T/web; run >/dev/null; echo 000 > $T/web
out=$(run); expect "recovering by itself resets the clock" '"confirming":true'
reset; echo 000 > $T/web; echo cycle > $T/fixes; run >/dev/null; age 400
out=$(run); expect "services restart didn't help" '"healthy":false.*"action":"restarted its services","fixed":false'
out=$(run); expect "then a power cycle" '"action":"power cycled it","fixed":true'; is "clean shutdown first" "$(log)" "services shutdown start "
reset; echo 000 > $T/web; rm $T/agent; touch $T/stuck; echo cycle > $T/fixes; run >/dev/null; age 400
out=$(run); expect "hung guest: power cycled" '"action":"power cycled it","fixed":true'; is "forced off when stuck" "$(log)" "shutdown destroy start "
reset; echo "in shutdown" > $T/dom; echo 000 > $T/web; rm $T/agent; touch $T/stuck; echo cycle > $T/fixes; run >/dev/null; age 400
out=$(run); expect "stuck shutting down: power cycled" '"action":"power cycled it","fixed":true'
reset; echo 11 > $T/inside; echo services > $T/fixes; out=$(run); expect "datastore not mounted" '"problem":"[^"]*mount'
age 400; out=$(run); expect "remounted" '"fixed":true'
reset; echo 10 > $T/inside; out=$(run); expect "a service stopped" '"problem":"[^"]*service'
reset; echo 12 > $T/inside; run >/dev/null; age 400; out=$(run); expect "slow datastore: reported" '"healthy":false,"problem":"[^"]*answer.*"confirming":false'; is "slow datastore is left alone" "$(log)" ""
reset; echo paused > $T/dom; out=$(run); age 400; out=$(run); expect "paused: reported" '"healthy":false,"problem":"[^"]*paused'; is "paused is left alone" "$(log)" ""
reset; echo "shut off" > $T/dom; echo "OB DISCHRG" > $T/ups; out=$(run); expect "on battery: waits" '"waiting":"[^"]*battery'; is "not started" "$(log)" ""
echo "OL CHRG" > $T/ups; echo start > $T/fixes; out=$(run); expect "power back: started" '"fixed":true'
reset; echo "shut off" > $T/dom; echo $$ > $T/nut.pid; out=$(run); expect "nut-actions busy: waits" '"waiting":"[^"]*nut-actions'; is "not started" "$(log)" ""
echo 99999999 > $T/nut.pid; out=$(run); expect "stale pid file is ignored" '"action":"started it"'
reset; echo "shut off" > $T/dom; touch $T/nostart; out=$(run); expect "start refused" '"fixed":false.*"error":"[^"]*storage file'
run >/dev/null; run >/dev/null; out=$(run); expect "gives up after 3 repairs a day" '"action":null.*"gave_up":true'; is "3 starts" "$(log)" "start start start "
reset; touch $T/nolibvirt; out=$(run); expect "libvirt down: reported" '"healthy":false,"problem":"[^"]*hypervisor'; is "nothing done" "$(log)" ""
reset; printf 'pbs; reboot url=https://x\n' > $T/conf; out=$(run); expect "bad line is reported, not run" '"problem":"[^"]*vm-heal.conf'; is "nothing done" "$(log)" ""
reset; printf 'pbs url=https://x mount=/a;reboot\n' > $T/conf; out=$(run); expect "bad option is reported" '"problem":"[^"]*vm-heal.conf'
reset; rm $T/conf; out=$(run); expect "no list" '"configured":false'
reset; ( flock 9; sleep 2 ) 9> $T/lock & sleep 0.3; out=$(run); expect "one at a time" '"skipped":"[^"]*running'; wait
reset; echo "shut off" > $T/dom; out=$(run "heal-vms pbs"); expect "takes no arguments" '"error":"unknown command"'; is "untouched" "$(log)" ""
rm -rf $T /tmp/h.php
exit $fail
