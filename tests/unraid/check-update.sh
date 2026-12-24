#!/bin/bash
# Exercises the update-containers command of deploy/unraid/userscripts-report.php on a Linux host with php
# (run on Unraid): pipe the script in as /tmp/r.php first, then
#   ssh root@unraid 'bash -s' < tests/unraid/check-update.sh
# docker, Unraid's update script and its registry lookup are all fakes under /tmp: no real container is touched.
set -u
T=/tmp/uptest; rm -rf $T; mkdir -p $T/bin $T/dm/include $T/dm/scripts $T/ab $T/abtmp $T/c $T/web/webGui/include
sed -e "s#/boot/config/unraid-agent/auto-update.conf#$T/conf#" -e "s#/boot/config/plugins/appdata.backup#$T/ab#" \
    -e "s#/tmp/appdata.backup#$T/abtmp#" -e "s#/usr/local/emhttp#$T/web#g" -e "s#const UPDATE_LOCK = .*#const UPDATE_LOCK = '$T/lock';#" \
    -e "s#const PULL_DELAY = [0-9]*#const PULL_DELAY = 0#" \
    -e "s#exec('docker '#exec('bash $T/bin/docker '#" -e "s# docker pull -q # bash $T/bin/docker pull -q #" \
    -e "s#exec(DOCKER_MANAGER#exec('bash ' . DOCKER_MANAGER#" /tmp/r.php > $T/r.php
# Every call must go to a fake (named outright: /tmp may be noexec, so PATH alone would find the real docker).
[ "$(grep -c "bash $T/bin/docker\|'bash ' . DOCKER_MANAGER" $T/r.php)" = 3 ] && [ "$(grep -c 'exec(' $T/r.php)" = "$(grep -c 'exec(' /tmp/r.php)" ] \
  && ! grep -q "exec('docker \| docker pull" $T/r.php || { echo "FAIL fakes not in place"; exit 1; }
mkdir -p $T/web/plugins; ln -s $T/dm $T/web/plugins/dynamix.docker.manager
echo '<?php function parse_plugin_cfg($a,$b=false){return [];} function _var($a,$b=null,$c=""){return $c;}' > $T/web/webGui/include/Wrappers.php
echo "<?php class DockerUpdate { function getRemoteVersionV2(\$i) { return trim(@file_get_contents('$T/remote')) ?: null; } }" > $T/dm/include/DockerClient.php
# Fake docker: a container is a file "image-id running"; the tag's image is $T/local as "id digest".
cat > $T/bin/docker <<'D'
#!/bin/bash
T=/tmp/uptest
case "$1 $2" in
  "info "*|"info") [ ! -e $T/nodocker ];;
  "container inspect") f=$T/c/${@: -1}; [ -f $f ] || { echo "No such container" >&2; exit 1; }; read i r < $f
     echo "[{\"Image\":\"$i\",\"State\":{\"Running\":$r},\"Config\":{\"Image\":\"ghcr.io/x/app\"}}]";;
  "image inspect") read i d < $T/local; echo "[{\"Id\":\"$i\",\"RepoDigests\":[\"ghcr.io/x/app@$d\"]}]";;
  "image rm") echo "$3" >> $T/removed;;
  "pull "*) echo pull >> $T/pulls; n=$(cat $T/refuse 2>/dev/null || echo 0)
     if [ "$n" -gt 0 ]; then echo $((n-1)) > $T/refuse; echo "toomanyrequests: retry-after" >&2; exit 1; fi
     echo "sha256:new $(cat $T/remote)" > $T/local;;
esac
D
cat > $T/dm/scripts/update_container <<'D'
#!/bin/bash
T=/tmp/uptest; echo "$1" >> $T/recreated
[ -e $T/lose ] && { rm $T/c/$1; exit 0; }
[ -e $T/stuck ] && exit 0
read i r < $T/c/$1; read l d < $T/local; [ -e $T/stops ] && r=false; echo "$l $r" > $T/c/$1
D
fail=0
reset() { rm -rf $T/{c,pulls,refuse,recreated,removed,lose,stuck,stops,nodocker} $T/ab/config.json; mkdir $T/c
  printf '# test\none\ntwo\n' > $T/conf; echo sha256:dnew > $T/remote; echo "sha256:old sha256:dold" > $T/local
  echo "sha256:old true" > $T/c/one; echo "sha256:old true" > $T/c/two; }
run() { SSH_ORIGINAL_COMMAND="${1:-update-containers}" php $T/r.php; }
expect() { if [[ "$out" =~ $2 ]]; then echo "ok   $1"; else echo "FAIL $1: ${out:0:300}"; fail=1; fi; }
is() { if [ "$2" = "$3" ]; then echo "ok   $1"; else echo "FAIL $1: got '$2', want '$3'"; fail=1; fi; }
n() { [ -f $T/$1 ] && wc -l < $T/$1 || echo 0; }

reset; out=$(run); expect "updates both" '"updated":\["one","two"\],"error":null,"broken":\[\]'
is "one pull for the pair" "$(n pulls)" 1; is "both on the new image" "$(cat $T/c/one $T/c/two | sort -u)" "sha256:new true"
is "old image removed" "$(cat $T/removed)" "sha256:old"
out=$(run); expect "second run has nothing to do" '"updated":\[\],"error":null'; is "no second recreate" "$(n recreated)" 2
reset; echo "sha256:new sha256:dnew" > $T/local; echo "sha256:new true" > $T/c/one
out=$(run); expect "only the one left behind" '"updated":\["two"\]'; is "no pull needed" "$(n pulls)" 0
reset; echo 2 > $T/refuse; out=$(run); expect "refused twice, then works" '"updated":\["one","two"\],"error":null'
reset; echo 9 > $T/refuse; out=$(run); expect "refused every time" '"updated":\[\],"error":"[^"]*toomanyrequests'
is "containers untouched after a refused pull" "$(n recreated)" 0
reset; : > $T/remote; out=$(run); expect "registry unreadable" '"updated":\[\],"error":"[^"]*registry'; is "untouched" "$(n recreated)" 0
reset; touch $T/stuck; out=$(run); expect "still on the old image" '"updated":\[\],"error":"[^"]*still[^"]*","broken":\[\]'
reset; touch $T/lose; out=$(run); expect "container lost" '"broken":\["one"'; is "stops after losing one" "$(n recreated)" 1
reset; touch $T/stops; out=$(run); expect "didn't start again" '"broken":\["one"'; is "stops after a failed start" "$(n recreated)" 1
reset; echo "sha256:old false" > $T/c/two; out=$(run); expect "stopped container updated" '"updated":\["one","two"\]'
is "and left stopped" "$(cat $T/c/two)" "sha256:new false"
reset; rm $T/c/two; out=$(run); expect "missing container reported, other updated" '"updated":\["one"\].*"broken":\["two"\]'
reset; touch $T/nodocker; out=$(run); expect "docker down" '"skipped":"[^"]*Docker'; is "untouched" "$(n recreated)" 0
reset; date -d '+10 minutes' '+{"backupFrequencyHour":"%-H","backupFrequencyMinute":"%-M"}' > $T/ab/config.json
out=$(run); expect "backup about to start" '"skipped":"[^"]*backup'; is "untouched" "$(n recreated)" 0
reset; date -d '+40 minutes' '+{"backupFrequencyHour":"%-H","backupFrequencyMinute":"%-M"}' > $T/ab/config.json
out=$(run); expect "backup far off" '"updated":\["one","two"\]'
reset; ( flock 9; sleep 3 ) 9> $T/abtmp/lock & sleep 0.5; out=$(run); expect "backup running" '"skipped":"[^"]*backup'; wait; rm $T/abtmp/lock
reset; printf 'one; rm -rf /\n../x\n' > $T/conf; out=$(run); expect "bad names ignored" '"configured":false'
reset; rm $T/conf; out=$(run); expect "no list" '"configured":false'
reset; out=$(run "update-containers one"); expect "takes no arguments" '"error":"unknown command"'; is "untouched" "$(n recreated)" 0
rm -rf $T /tmp/r.php
exit $fail
