#!/bin/sh
# Mark USB Root · 应用与快捷开关总控
# 放在车机 /home/tesla/mark-apps.sh（持久目录），车机重启后也能手动开关 / 刷新图标。
# 用法：sh /home/tesla/mark-apps.sh <组> [on|off|status]，或 icons / ui / restore / status
CTL=/opt/games/usr/appstore/bin/appstore-ctl.sh
GEST=/opt/games/usr/appstore/bin/hongguo-gestures.sh
HB=/home/tesla/ai-highbeam.sh
allplay_tar(){
  case "$(cat /etc/customer-version 2>/dev/null)" in
    *300.12*) [ -f /var/car-menu/allplay-tesla-deploy-300.12.tar.gz ] && { echo /var/car-menu/allplay-tesla-deploy-300.12.tar.gz; return; } ;;
  esac
  echo /var/car-menu/allplay-tesla-deploy.tar.gz
}
TAR=$(allplay_tar)
AP=/tmp/allplay-tesla
WEBAPPS=/usr/tesla/UI/assets/web-apps
SRC=/opt/games/usr/appstore/webapps
STATE=/opt/games/usr/appstore/state
REPO=/home/tesla/mark-apps-repo
APPIDS="appstore.hub hongguo.drama root.cockpit tesla.toolbox tailscale.vpn zerotier.one sys.hud carplay.native"
# SR 显示增强（lane-smooth-tesla）：只动 /var/car-menu 副本 + bind，不写 /usr 原件
APVA=/usr/tesla/UI/lib/libApVizGodot.so.1.0.0
APVZ=/usr/tesla/UI/assets/ap_visualization.zip
APVCZ=/var/car-menu/ap_visualization.patch
APV_ORIG_ZIP=c87b77f94d0cb5871e52e81ac01ff29b68f5fd1f41a77a7e33fe004ced9eabf0
APV_NEW_LIB=cd80f22434d5922971b8c1aad18a90baf776e4a26618845fba998fe38c0a624b
APV_NEW_ZIP=eb252881917f98b43376123420ab15eb744a8fae80c7d5ee55e8c89fa44fb1d6
case "$(cat /etc/customer-version 2>/dev/null)" in
  *300.12*)
    APVCA_NAME=libApVizGodot-300.12.patch
    APV_ORIG_LIB=101d587fafbb410ed6fbe924da815d72eff31f2a24378709fdb97d151fad4f0e
    APV_LIB_OK="9aeaea2f624812faac7cb9a1a1266febf6e6be7087a7455052a4a95660a02e1a"
    ;;
  *)
    APVCA_NAME=libApVizGodot.patch
    APV_ORIG_LIB=2b302656634bd2acfbfc0e7c4e16c07c253bddf3503e00a7b60e6acda98faa6d
    # 允许官方产物 + 路口鸟瞰版 + 本地复现产物（zlib 压缩流差异会导致哈希不同，解压内容一致）
    APV_LIB_OK="$APV_NEW_LIB abfd2767deb40648d5a44ca13d1edcb7cdd85c99d646232eb8528c27f71dba72 ec33ddb2368313fb5d4568cb71e3467a492a73f34fb5ec209bbfe0e3770dc14e"
    ;;
esac
APVCA="/var/car-menu/$APVCA_NAME"
APV_ZIP_OK="$APV_NEW_ZIP c03c44875e2a05d2a00d4e99fad0d77129499fb23cba277245d37e66726dacd9 21f48008967ac11fc1a382b255876edb7f3379e919b12381a275b110e69f9ba1"
ACTIVE=/opt/games/run/chromium/config.active
CAMKEYS="FEATURE_CamViewerServiceEnabled GUI_CamViewerServiceEnabled GUI_mobileCameraAccessEnabled GUI_mobileAccessEnabled FEATURE_webcamEnabled"
RDCAM=/tmp/dashcam/remote_dashcam_enabled
RDPHOTO=/tmp/dashcam/remote_photobooth_enabled
FSTATE=/var/car-menu/feature-state

# ---------- GitHub 功能仓库真实补丁引擎（按各仓库 patches.txt 刷入 / 回退） ----------
CG=/var/car-menu/libGUI.patch
CV=/var/car-menu/libVAPI.patch
CU=/var/car-menu/libUtils.patch
getb(){ od -An -tx1 -j "$2" -N "$3" "$1" 2>/dev/null | tr -d ' \n'; }
hex2esc(){ echo "$1" | sed 's/../\\x&/g'; }
putb(){ printf '%b' "$(hex2esc "$4")" | dd of="$1" bs=1 seek="$2" conv=notrunc status=none 2>/dev/null; }

# 每条: "副本文件 偏移 长度 原厂十六进制 补丁十六进制"
SUMMON_SITES="
$CG 47460321 18 c5f857c06685c90f85b2010000c5fa114318 c7431800007a449090909090909090909090
$CG 47460353 18 c5f857c06685c90f8582010000c5fa11431c c7431c00007a449090909090909090909090
$CU 4706215 5 e8a474e3ff b801000000
"
AUTOSHIFT_SITES="
$CG 63861024 4 4883ec08 b001c390
$CG 63861072 4 55534883 b001c390
$CV 7559456 4 4883ec08 b001c390
$CV 7559504 4 55534883 b001c390
"
# 车侧实时摄像头 mod（GUI 4 处 + QtCarServer 4 处，按固件版本自动选偏移）
CS=/var/car-menu/QtCarServer.patch
case "$(cat /etc/customer-version 2>/dev/null)" in
  *300.12*)
    LIVECAM_GUI_SITES="
$CG 63858208 6 55534883ec28 b801000000c3
$CG 63858336 6 55534883ec38 b801000000c3
$CG 63903552 6 4156534883ec b801000000c3
$CG 63902336 5 55534883ec b001c39090
"
    LIVECAM_SRV_SITES="
$CS 12682816 6 55534883ec28 b801000000c3
$CS 12683120 6 5553488d35e7 b801000000c3
$CS 12733840 6 415455534883 b801000000c3
$CS 12732496 5 55534883ec b001c39090
"
    ;;
  *)
    LIVECAM_GUI_SITES="
$CG 63868768 6 55534883ec28 b801000000c3
$CG 63868896 6 55534883ec38 b801000000c3
$CG 63914208 6 4156534883ec b801000000c3
$CG 63912992 5 55534883ec b001c39090
"
    LIVECAM_SRV_SITES="
$CS 12682176 6 55534883ec28 b801000000c3
$CS 12682480 6 5553488d35c7 b801000000c3
$CS 12733296 6 415455534883 b801000000c3
$CS 12731952 5 55534883ec b001c39090
"
    ;;
esac
# 行车观影 / 剧场：theater-video 12 处（INFOZ 2026.26.200.11）
THEATER_SITES="
$CG 47288112 6 415455534883 b001c3909090
$CG 53530928 6 4156534883ec b801000000c3
$CG 63853440 6 4156534883ec b001c3909090
$CG 48202226 6 e879e655ff48 b80100000048
$CG 48202363 6 e8f0e555ff3c b8010000003c
$CG 48202385 6 e8dae555ff84 b80100000084
$CG 48202661 6 e8c6e455ff84 b80100000084
$CG 48203656 6 e8e3e055ff84 b80100000084
$CG 48057770 6 e8a11a58ff84 31c090909084
$CG 48058333 6 e86e1858ff40 31c090909040
$CG 48058341 6 750484c07455 eb5984c07455
$CG 48203909 6 e8e6f155ff4c e8c6f155ff4c
"
# 行车喇叭 / 自定义喇叭音效（Bu-TianLie/coilshift-repo horn-in-drive + boombox-in-drive）
# INFOZ 2026.26.200.11 按符号重定位后的 5 处新增补丁；依赖 THEATER_SITES 的外放扬声器基础门控
HORN_SITES="
$CG 48198667 5 e840f455ff 31c0909090
$CG 48211545 5 e852ca55ff b801000000
$CG 48169201 5 e8ea2651ff e83a6d5cff
$CG 48169684 5 e8072551ff e8576b5cff
$CG 48169704 5 e8f32451ff e8436b5cff
"
# FSD 控制权：GUI 12 处 + VAPI 16 处（INFOZ 2026.26.200.11，逐点刷入/回退，不整库卸载）
FSDCONTROL_SITES="
$CG 47040880 5 55534883ec b001c39090
$CG 47041008 5 55534883ec b001c39090
$CG 47042240 5 4155415455 b001c39090
$CG 63857824 5 4154555348 b001c39090
$CG 63860672 5 4154555348 b001c39090
$CG 63981584 5 4155415455 b001c39090
$CG 63995552 5 4157415641 b001c39090
$CG 64004080 5 4154555348 b001c39090
$CG 64004352 5 4156534883 b001c39090
$CG 64004512 5 4154555348 b001c39090
$CG 64004672 5 4155415455 b001c39090
$CG 64005184 5 4883ec08e8 b001c39090
$CV 7556256 5 4154555348 b001c39090
$CV 7559104 5 4154555348 b001c39090
$CV 7567200 6 55534883ec28 b801000000c3
$CV 7567328 6 55534883ec38 b801000000c3
$CV 7611424 6 55534883ec28 b801000000c3
$CV 7612640 6 4156534883ec b801000000c3
$CV 7680016 5 4155415455 b001c39090
$CV 7693984 5 4157415641 b001c39090
$CV 7702512 5 4154555348 b001c39090
$CV 7702784 5 4156534883 b001c39090
$CV 7702944 5 4154555348 b001c39090
$CV 7703104 5 4155415455 b001c39090
$CV 7703616 5 4883ec08e8 b001c39090
$CV 7967536 5 55534883ec b001c39090
$CV 7967664 5 55534883ec b001c39090
$CV 7968896 5 4155415455 b001c39090
"
# 可分发资源包（离线安装包 / 去工厂门控脚本等），车机重启不丢
BUNDLE=/var/car-menu/mark-apps-bundle
HLRUN=$BUNDLE/livecam/hl_run.patched
[ -f "$HLRUN" ] || HLRUN=/var/tmp/infoz_livecam_patch/hl_run.patched

# 按目标车机实际 /etc/sv/hermes-livestream/run 现场生成去工厂门控版，固件自适应
make_hl_patched(){
  RUN=/etc/sv/hermes-livestream/run
  [ -f "$RUN" ] || return 1
  mkdir -p "$BUNDLE/livecam"
  [ -f "$BUNDLE/livecam/hl_run.orig" ] || cp "$RUN" "$BUNDLE/livecam/hl_run.orig"
  awk '
    BEGIN{st=0}
    /^if \/usr\/bin\/is-factory-gated/ {st=1; next}
    st==1 && /^fi$/ {st=2; next}
    st==1 {next}
    st==2 && /^[[:space:]]*$/ {st=0; next}
    st==2 {st=0}
    {print}
  ' "$BUNDLE/livecam/hl_run.orig" > "$BUNDLE/livecam/hl_run.patched"
  chmod 0755 "$BUNDLE/livecam/hl_run.patched"
  HLRUN=$BUNDLE/livecam/hl_run.patched
}

# 若存在重定位表，覆盖内嵌偏移（适配不同固件版本）
load_relocated_sites(){
  SCONF=$BUNDLE/sites.conf
  [ -f "$SCONF" ] || return 0
  for k in SUMMON_SITES AUTOSHIFT_SITES LIVECAM_GUI_SITES LIVECAM_SRV_SITES THEATER_SITES HORN_SITES FSDCONTROL_SITES; do
    v=$(sed -n "s/^${k}=//p" "$SCONF" | head -1)
    # sites.conf 里是 KEY="$CG ..." 形式：先剥外层引号，再把 $CG/$CV/$CU/$CS 占位符展开成真实路径
    v=${v#\"}; v=${v%\"}; v=${v#\'}; v=${v%\'}
    [ -n "$v" ] || continue
    v=$(printf '%s' "$v" | sed -e "s|\\\$CG|$CG|g" -e "s|\\\$CV|$CV|g" -e "s|\\\$CU|$CU|g" -e "s|\\\$CS|$CS|g")
    # sites.conf 是单行空格分隔的多组，sites_state/apply_sites 按“一行一组”读取，这里统一重排成每行 5 列
    v=$(printf '%s\n' "$v" | awk '{for(i=1;i<=NF;i++)t[++n]=$i} END{for(i=1;i+4<=n;i+=5)printf "%s %s %s %s %s\n",t[i],t[i+1],t[i+2],t[i+3],t[i+4]}')
    [ -n "$v" ] && eval "$k=\"\$v\""
  done
}
load_relocated_sites
# 300.12 专用 livecam-car 偏移（优先于旧版 sites.conf）
case "$(cat /etc/customer-version 2>/dev/null)" in
  *300.12*)
    LIVECAM_GUI_SITES="
$CG 63858208 6 55534883ec28 b801000000c3
$CG 63858336 6 55534883ec38 b801000000c3
$CG 63903552 6 4156534883ec b801000000c3
$CG 63902336 5 55534883ec b001c39090
"
    LIVECAM_SRV_SITES="
$CS 12682816 6 55534883ec28 b801000000c3
$CS 12683120 6 5553488d35e7 b801000000c3
$CS 12733840 6 415455534883 b801000000c3
$CS 12732496 5 55534883ec b001c39090
"
    ;;
esac
# 输出 on / off / partial
sites_state(){
  ssites="$1"; n=0; on=0
  while read -r sf so sl soo sp; do
    [ -z "$sf" ] && continue
    cur=$(getb "$sf" "$so" "$sl")
    [ "$cur" = "$sp" ] && on=$((on+1))
    [ "$cur" = "$soo" ] || [ "$cur" = "$sp" ] || n=$((n+1))
  done <<EOF
$ssites
EOF
  if [ "$n" = 0 ] && [ "$on" -gt 0 ]; then echo on
  elif [ "$on" = 0 ]; then echo off
  else echo partial; fi
}
# 补丁副本不存在时，从当前原厂文件现场生成（新用户车上首次安装）
seed_patch_copy(){
  case "$1" in
    "$CG") src=/usr/tesla/UI/lib/libQtCarGUI.so.1.0.0 ;;
    "$CV") src=/usr/tesla/UI/lib/libQtCarVAPI.so.1.0.0 ;;
    "$CU") src=/usr/tesla/UI/lib/libQtCarUtils.so.1.0.0 ;;
    "$CS") src=/usr/tesla/UI/bin/QtCarServer ;;
    *) return 1 ;;
  esac
  [ -f "$src" ] || return 1
  mkdir -p "$(dirname "$1")" || return 1
  cp -a "$src" "$1" || return 1
  echo "   + 已从原厂文件生成补丁副本 $1"
  return 0
}
# 先全量预检再写入，避免半刷
apply_sites(){
  asites="$1"; adir="$2"
  [ -n "$(printf '%s' "$asites" | tr -d ' \t\n')" ] || { echo "!! 当前固件未适配此功能（sites.conf 中没有可用偏移），已取消"; return 1; }
  while read -r sf so sl soo sp; do
    [ -z "$sf" ] && continue
    if [ ! -f "$sf" ]; then seed_patch_copy "$sf" || { echo "!! 缺少副本 $sf，已取消"; return 1; }; fi
    cur=$(getb "$sf" "$so" "$sl")
    if [ "$cur" != "$soo" ] && [ "$cur" != "$sp" ]; then
      echo "!! $sf @$so 字节非预期 [$cur]，已取消，未改动任何文件"; return 1
    fi
  done <<EOF
$asites
EOF
  changed=0
  while read -r sf so sl soo sp; do
    [ -z "$sf" ] && continue
    cur=$(getb "$sf" "$so" "$sl")
    if [ "$adir" = on ] && [ "$cur" = "$soo" ]; then
      putb "$sf" "$so" "$sl" "$sp"; changed=$((changed+1))
    elif [ "$adir" = off ] && [ "$cur" = "$sp" ]; then
      putb "$sf" "$so" "$sl" "$soo"; changed=$((changed+1))
    fi
  done <<EOF
$asites
EOF
  echo "   已$([ "$adir" = on ] && echo 刷入 || echo 回退) $changed 处补丁"
}
# 只有字节真的变化时才重启车机 UI，重复点安装/删除不会黑屏
restart_ui_if_changed(){
  n="$(printf '%s\n' "$1" | sed -n 's/.* \([0-9][0-9]*\) 处补丁/\1/p')"
  if [ "${n:-0}" -gt 0 ]; then
    /sbin/sv restart qtcar >/dev/null 2>&1
    /sbin/sv restart qtcar-vehicle >/dev/null 2>&1
    echo "   已重启车机 UI（黑屏约 10 秒）"; sleep 10
  else
    echo "   字节已是目标状态，无需重启 UI"
  fi
}
ensure_patch_mounts(){
  for pair in "$CG:/usr/tesla/UI/lib/libQtCarGUI.so.1.0.0" \
              "$CV:/usr/tesla/UI/lib/libQtCarVAPI.so.1.0.0" \
              "$CU:/usr/tesla/UI/lib/libQtCarUtils.so.1.0.0"; do
    src=${pair%%:*}; dst=${pair##*:}
    if ! grep -q " $dst " /proc/mounts 2>/dev/null; then
      umount -l "$dst" 2>/dev/null
      mount --bind "$src" "$dst" 2>/dev/null || { echo "!! 挂载 $dst 失败"; return 1; }
    fi
    mount -o remount,bind,exec,nosuid,nodev "$dst" 2>/dev/null
  done
}

sdv(){ /usr/local/bin/sdv "$@" >/dev/null 2>&1 || true; }
# 受保护数据值必须走 CenterDisplayDbus.DataSetValueRequest，否则普通 sdv 会断言失败
setprot(){ dbus-send --system --print-reply --dest=com.tesla.CenterDisplayDbus /LocalDataValue com.tesla.LocalDataValue.DataSetValueRequest string:"$1" variant:boolean:"$2" >/dev/null 2>&1; }
setall(){ setprot "$1" "$2"; sdv "$1" "$2"; }
dv(){ dbus-send --system --print-reply=literal --dest=com.tesla.Debug /Debug com.tesla.Debug.get_data_value string:"$1" 2>/dev/null | tail -1 | tr -d ' \r\n'; }
yesno(){ [ "$1" = "true" ] && echo ON || echo OFF; }
appstore_up(){ pgrep -f appstore-daemon >/dev/null 2>&1; }
carplay_up(){ pgrep -f 'allplay-rootd|carplay-supervisor' >/dev/null 2>&1; }

status_one(){
  g="$1"
  case "$g" in
    appstore)
      echo "[应用商店 PlaidBox] daemon=$(appstore_up && echo ON || echo OFF) statusbar=$(pgrep -f plaidbox-statusbar >/dev/null 2>&1 && echo ON || echo OFF)"
      echo "  webapp挂载=$(grep -q " $WEBAPPS " /proc/mounts && echo ON || echo OFF)  autostart=$(grep -c '"enabled": true' /opt/games/usr/appstore/state/autostart.json 2>/dev/null || echo '?')"
      echo "  已装webapp: $(ls /opt/games/usr/appstore/webapps/ 2>/dev/null | tr '\n' ' ')"
      ;;
    carplay)
      echo "[CarPlay AllPlay] $(carplay_up && echo ON || echo OFF) 部署目录=$([ -x "$AP/restart_media.sh" ] && echo 存在 || echo 缺失)"
      pgrep -af "carplay-|allplay-" 2>/dev/null | grep -v "sh -c" | head -8 | sed 's/^/  /'
      ;;
    hongguo)
      echo "[红果短剧] webapp=$([ -d "$WEBAPPS/hongguo.drama" ] && echo 已安装 || echo 未安装) 顶栏下滑手势=$(yesno "$(dv MUSIC_appDismissGestureEnabled)")"
      echo "  当前窗口=$(cat "$ACTIVE" 2>/dev/null)"
      ;;
    highbeam)
      echo "[远光灯] GUI_autoHiLoBeamOnRequest=$(dv GUI_autoHiLoBeamOnRequest) VAPI_highBeamLights=$(dv VAPI_highBeamLights)"
      ;;
    livecam)
      echo "[实时摄像头补丁] 动态值："
      for k in $CAMKEYS; do echo "  $k=$(dv $k)"; done
      echo "  补丁挂载=$(grep -q " /usr/tesla/UI/lib/libQtCarGUI.so.1.0.0 " /proc/mounts && echo ON || echo OFF)"
      ;;
    services)
      echo "[关键服务]"
      for s in qtcar chromium chromium-webapp-http hermes-livestream; do printf "  %-24s %s\n" "$s" "$(/sbin/sv status "$s" 2>/dev/null | head -1 | sed 's/^/  /')"; done
      ip netns exec chromium-nointernet curl -s -o /dev/null -w "  webapp HTTP 29941 = %{http_code}\n" --max-time 3 http://127.0.0.1:29941/ 2>/dev/null || true
      ;;
  esac
}

status_all(){
  for g in appstore carplay hongguo highbeam livecam services; do status_one "$g"; done
  apv_status
}

apps_status(){
  echo "[应用图标 / 功能栏]  源目录=/opt/games/usr/appstore/webapps"
  for d in /opt/games/usr/appstore/webapps/*/; do
    id="$(basename "$d")"; w="$d/webapp.json"
    if [ -f "$w" ]; then
      title="$(grep -o '\"title\": \"[^\"]*' "$w" | head -1 | sed 's/.*\"title\": \"//')"
      vis="$(grep -o '\"showInLauncher\": [a-z]*' "$w" | head -1 | sed 's/.*: //')"
      [ "$vis" = "true" ] && st="显示" || st="隐藏"
      printf "  %-20s %-16s 图标=%s  icon.png=%s\n" "$id" "$title" "$st" "$([ -f "$d/icon.png" ] && echo 有 || echo 无)"
    else
      printf "  %-20s %-16s 图标=无（状态栏/服务类，不在功能栏）\n" "$id" ""
    fi
  done
}

# ---------- 之前装过的功能 / 补丁仓库（面板 ② 配置表直接开关） ----------
FEATURE_IDS="autoshift fsdcontrol summon theater horn livecam-car sentry wifihotspot lanesmooth mgr usbroot"

patch_up(){ grep -q " /car-menu/$1 " /proc/self/mountinfo 2>/dev/null; }
# bind 挂载在 /proc/mounts 里第一列只显示底层设备，必须用 mountinfo 的 root($4)+目标($5) 判定
mount_up(){ awk -v s="$1" -v t="$2" '$5==t && (s==$4 || substr(s,length(s)-length($4)+1)==$4) {f=1} END{exit !f}' /proc/self/mountinfo 2>/dev/null; }

feature_val(){
  case "$1" in
    autoshift)    st=$(sites_state "$AUTOSHIFT_SITES"); d=$(dv GUI_autoshiftDR)
                  case "$st" in
                    on)  [ "$d" = "true" ] && echo "已刷入·开启" || echo "已刷入·开关关" ;;
                    off) echo "未刷入（仅数据值：$([ "$d" = "true" ] && echo 开 || echo 关)）" ;;
                    *)   echo "部分刷入·需重装" ;;
                  esac ;;
    fsdcontrol)   st=$(sites_state "$FSDCONTROL_SITES")
                  mg=NO; mount_up "$CG" /usr/tesla/UI/lib/libQtCarGUI.so.1.0.0 && mg=YES
                  mv=NO; mount_up "$CV" /usr/tesla/UI/lib/libQtCarVAPI.so.1.0.0 && mv=YES
                  case "$st" in
                    on)  [ "$mg" = YES ] && [ "$mv" = YES ] && echo "已刷入·开启" || echo "已刷入·未挂载" ;;
                    off) echo "未刷入（已回退原厂）" ;;
                    *)   echo "部分刷入·需重装" ;;
                  esac ;;
    summon)       st=$(sites_state "$SUMMON_SITES")
                  case "$st" in
                    on) echo "已刷入·1000m" ;;
                    off) echo "未刷入·距离$(dv GUI_smartSummonLeashTravelMeters)m" ;;
                    *)  echo "部分刷入·需重装" ;;
                  esac ;;
    theater)      st=$(sites_state "$THEATER_SITES")
                  mg=NO; mount_up "$CG" /usr/tesla/UI/lib/libQtCarGUI.so.1.0.0 && mg=YES
                  case "$st" in
                    on)  [ "$mg" = YES ] && echo "已刷入·生效" || echo "已刷入·未挂载" ;;
                    off) echo "未刷入（已回退原厂）" ;;
                    *)   echo "部分刷入·需重装" ;;
                  esac ;;
    horn)         st=$(sites_state "$HORN_SITES"); base=$(sites_state "$THEATER_SITES")
                  mg=NO; mount_up "$CG" /usr/tesla/UI/lib/libQtCarGUI.so.1.0.0 && mg=YES
                  case "$st" in
                    on)  if [ "$base" = on ] && [ "$mg" = YES ]; then echo "已刷入·生效"
                         else echo "已刷入·基础门控$([ "$base" = on ] && echo 正常 || echo 缺失)/$([ "$mg" = YES ] && echo 已挂载 || echo 未挂载)"; fi ;;
                    off) echo "未刷入（已回退原厂）" ;;
                    *)   echo "部分刷入·需重装" ;;
                  esac ;;
    livecam-car)  g=$(sites_state "$LIVECAM_GUI_SITES"); s=$(sites_state "$LIVECAM_SRV_SITES")
                  mg=NO; mount_up "$CG" /usr/tesla/UI/lib/libQtCarGUI.so.1.0.0 && mg=YES
                  ms=NO; mount_up "$CS" /usr/tesla/UI/bin/QtCarServer && ms=YES
                  mh=NO; mount_up "$HLRUN" /etc/sv/hermes-livestream/run && mh=YES
                  f=NO; [ -f "$RDCAM" ] && f=YES
                  c=$(dv GUI_mobileCameraAccessEnabled)
                  if [ "$g" = on ] && [ "$s" = on ] && [ "$mg" = YES ] && [ "$ms" = YES ] && [ "$mh" = YES ] && [ "$f" = YES ] && [ "$c" = true ]; then
                    echo "已刷入·全开"
                  elif [ "$g" = off ] && [ "$mh" != YES ] && [ "$f" != YES ]; then echo "未刷入·原厂"
                  else echo "部分生效(GUI=$g/$mg 服务端=$s/$ms 门控=$mh 远程标志=$f 手机画面=$c)"; fi ;;
    sentry)       d=$(dv GUI_sentryModeDefaultRequest); c=$(dv GUI_sentryModeCameraDetection)
                  p=NO; [ -f "$RDPHOTO" ] && p=YES
                  if [ "$d" = true ] && [ "$c" = true ]; then
                    echo "已开启·默认开$( [ "$p" = YES ] && echo '+远程录像' || echo '' )"
                  elif [ "$d" = false ] && [ "$c" = false ]; then echo "已关闭"
                  else echo "部分开启(默认=$d 摄像头侦测=$c)"; fi ;;
    wifihotspot)  wd=/opt/games/usr/appstore/webapps/kaiser.wifihotspot
                  if [ -d "$wd" ]; then
                    st=$(bash "$wd/backend/helper.sh" status 2>/dev/null)
                    act=$(echo "$st" | sed -n 's/.*"active":\([a-z]*\).*/\1/p')
                    err=$(echo "$st" | sed -n 's/.*"error":"\([^"]*\)".*/\1/p')
                    vis=NO; [ -f /usr/tesla/UI/assets/web-apps/kaiser.wifihotspot/webapp.json ] && vis=YES
                    tail="热点关闭"; [ "$act" = "true" ] && tail="热点运行中"
                    [ -n "$err" ] && tail="AP未就绪($err)"
                    echo "已安装·图标$([ "$vis" = YES ] && echo 已就位 || echo 未同步)·$tail"
                  else echo "未安装"; fi ;;
    livecam-own)  echo "手机端·需签名" ;;
    ipa)          echo "手机端·IPA" ;;
    hongguo)      if [ -d "$SRC/hongguo.drama" ]; then echo "已安装";
                  elif [ -f "$REPO/hongguo.drama.tar.gz" ]; then echo "未安装·有快照";
                  else echo "未安装"; fi ;;
    lanesmooth)   n="$(apv_layers "$APVZ" ap_visualization.patch 2>/dev/null || echo 0)";
                  if [ -n "$n" ] && [ "$n" != 0 ] && [ "$n" != BAD ]; then echo "ON(增强生效)";
                  elif [ -f "$APVCZ" ]; then echo "已刷入·未挂载"; else echo "未刷入"; fi ;;
    mgr)          if [ -f /home/thirdparty/apviz-models/scripts/start.sh ]; then
                    if pidof apviz-modelsd >/dev/null 2>&1; then echo "已安装·运行中"; else echo "已安装·已停止"; fi
                  elif [ -f /home/thirdparty/apviz-models/data/state/sources.json ]; then echo "未装完·有配置";
                  else echo "未安装"; fi ;;
    usbroot)      echo "面板基础·已连" ;;
    *)            echo "—" ;;
  esac
}

feature_status(){
  echo "[之前装过的功能 / 补丁仓库]"
  for id in $FEATURE_IDS; do
    printf "  FEATURESTATE %-16s %s\n" "$id" "$(feature_val "$id")"
  done
}

feature_on(){
  id="$1"
  case "$id" in
    autoshift)   echo ">> 安装自动换挡仓库补丁（drive-modes-tlssc：GUI/VAPI 共 4 处）并开启"
                 o=$(apply_sites "$AUTOSHIFT_SITES" on) || { echo "$o"; return 1; }; echo "$o"
                 ensure_patch_mounts || return 1
                 sdv GUI_autoshiftDR true; sdv VAPI_smartShiftStatus Enabled
                 mkdir -p "$FSTATE"; rm -f "$FSTATE/autoshift.off"
                 restart_ui_if_changed "$o" ;;
    fsdcontrol)  echo ">> 安装 FSD 控制权补丁（GUI 12 处 + VAPI 16 处，逐点刷入）"
                 o=$(apply_sites "$FSDCONTROL_SITES" on) || { echo "$o"; return 1; }; echo "$o"
                 ensure_patch_mounts || return 1
                 setall GUI_fsdControlEnabled true
                 restart_ui_if_changed "$o" ;;
    summon)      echo ">> 安装智能召唤仓库补丁（smart-summon-utils：距离固定 1000m + 配置变化不重启）"
                 o=$(apply_sites "$SUMMON_SITES" on) || { echo "$o"; return 1; }; echo "$o"
                 ensure_patch_mounts || return 1
                 restart_ui_if_changed "$o" ;;
    theater)    echo ">> 安装行车观影 / 剧场补丁（12 处，逐点刷入，不影响其他补丁）"
                 o=$(apply_sites "$THEATER_SITES" on) || { echo "$o"; return 1; }; echo "$o"
                 ensure_patch_mounts || return 1
                 restart_ui_if_changed "$o" ;;
    horn)        echo ">> 安装行车喇叭 / 自定义喇叭音效补丁（5 处，INFOZ 2026.26.200.11 重定位，持久生效）"
                 if [ "$(sites_state "$THEATER_SITES")" != on ]; then
                   echo "   先补齐外放扬声器基础门控（剧场 12 处）"
                   apply_sites "$THEATER_SITES" on || return 1
                 fi
                 o=$(apply_sites "$HORN_SITES" on) || { echo "$o"; return 1; }; echo "$o"
                 ensure_patch_mounts || return 1
                 restart_ui_if_changed "$o" ;;
    livecam-car) echo ">> 车侧实时摄像头 mod：刷入 GUI/服务端 8 处补丁 + 去工厂门控 + 远程录像标志"
                 ensure_patch_mounts || return 1
                 apply_sites "$LIVECAM_GUI_SITES" on || return 1
                 apply_sites "$LIVECAM_SRV_SITES" on || return 1
                 RUN=/etc/sv/hermes-livestream/run
                 mount_up "$CS" /usr/tesla/UI/bin/QtCarServer || {
                   umount -l /usr/tesla/UI/bin/QtCarServer 2>/dev/null
                   mount --bind "$CS" /usr/tesla/UI/bin/QtCarServer 2>/dev/null
                   mount -o remount,bind,exec,nosuid,nodev /usr/tesla/UI/bin/QtCarServer 2>/dev/null
                 }
                 make_hl_patched
                 if [ -f "$HLRUN" ] && ! mount_up "$HLRUN" "$RUN"; then
                   umount -l "$RUN" 2>/dev/null
                   mount --bind "$HLRUN" "$RUN" 2>/dev/null
                   mount -o remount,bind,exec,nosuid,nodev "$RUN" 2>/dev/null
                 fi
                 mkdir -p /tmp/dashcam "$FSTATE"
                 printf '\n' > "$RDCAM"; chown tesla:tesla "$RDCAM" 2>/dev/null; chmod 770 "$RDCAM" 2>/dev/null
                 printf '\n' > "$RDPHOTO"; chown tesla:tesla "$RDPHOTO" 2>/dev/null; chmod 770 "$RDPHOTO" 2>/dev/null
                 touch "$FSTATE/livecam-car.on"; rm -f "$FSTATE/livecam-car.off"
                 /sbin/sv up hermes-livestream >/dev/null 2>&1 || true
                 /sbin/sv restart qtcar-carserver >/dev/null 2>&1 || true
                 /sbin/sv restart qtcar >/dev/null 2>&1 || true
                 echo "   已重启车机 UI（黑屏约 10 秒）"; sleep 10
                 for i in 1 2 3 4 5 6 7 8; do
                   for k in $CAMKEYS; do setall "$k" true; done
                   sleep 2
                   [ "$(dv GUI_mobileCameraAccessEnabled)" = "true" ] && break
                 done
                 echo "   GUI_mobileCameraAccessEnabled=$(dv GUI_mobileCameraAccessEnabled)" ;;
    sentry)      echo ">> 开启哨兵模式 + 摄像头侦测 + 远程哨兵录像门控"
                 mkdir -p /tmp/dashcam "$FSTATE"
                 printf '\n' > "$RDPHOTO"; chown tesla:tesla "$RDPHOTO" 2>/dev/null; chmod 770 "$RDPHOTO" 2>/dev/null
                 setall GUI_sentryModeDefaultRequest true
                 setall GUI_sentryModeCameraDetection true
                 setall GUI_sentryModeUserAgreement true
                 touch "$FSTATE/sentry.on"
                 echo "   哨兵默认=$(dv GUI_sentryModeDefaultRequest) 摄像头侦测=$(dv GUI_sentryModeCameraDetection) 状态=$(dv GUI_sentryModeState)" ;;
    wifihotspot) echo ">> 安装车机 WiFi 热点 v1.0.3（PlaidBox L4 离线包侧载）"
                 WPKG=$BUNDLE/wifihotspot/kaiser.wifihotspot-1.0.3.tpkg.tar.gz
                 [ -f "$WPKG" ] || WPKG=/var/car-menu/kaiser.wifihotspot-1.0.3.tpkg.tar.gz
                 if [ ! -f "$WPKG" ]; then
                   mkdir -p "$BUNDLE/wifihotspot"
                   WPKG=$BUNDLE/wifihotspot/kaiser.wifihotspot-1.0.3.tpkg.tar.gz
                   echo "   从上游仓库拉取离线包..."
                   curl -sSL --max-time 90 -x "${HTTP_PROXY:-http://127.0.0.1:10808}" \
                     -o "$WPKG" "https://raw.githubusercontent.com/KumamotoX/tesla-wifi-hotspot-plaidbox/main/dist/kaiser.wifihotspot-1.0.3.tpkg.tar.gz" || true
                   [ -s "$WPKG" ] || curl -sSL --max-time 90 -o "$WPKG" \
                     "https://raw.githubusercontent.com/KumamotoX/tesla-wifi-hotspot-plaidbox/main/dist/kaiser.wifihotspot-1.0.3.tpkg.tar.gz" || true
                 fi
                 [ -s "$WPKG" ] || { echo "!! 缺少离线包 $WPKG（可先手动放到该路径）"; return 1; }
                 /bin/bash "$CTL" install-archive "$WPKG" L4 || return 1
                 sync_visible_apps
                 echo "   启动器出现「WiFi Hotspot / 车机 WiFi 热点」图标" ;;
    livecam-own) echo ">> https://github.com/981773252/tesla-cn-live-camera-mod"; echo "   先刷入本 mod 再签名 IPA；手机端操作，不在车机改动" ;;
    ipa)         echo ">> https://github.com/981773252/tesla-root-ios-live-camera-ipa"; echo "   Release v5 + 钥匙串 dylib；手机端签名安装，不在车机改动" ;;
    hongguo)     echo ">> 安装红果短剧"; app_install hongguo.drama ;;
    lanesmooth)  echo ">> 启用 SR 显示增强"; apv_on ;;
    mgr)         echo ">> 安装并启动车辆模型管理器（含桌面图标注册）";
                 if [ -f /home/tesla/mark-models.sh ]; then
                   if sh /home/tesla/mark-models.sh install; then
                     sh /home/tesla/mark-models.sh register --no-restart
                     # 上游 install.sh 会覆盖 register.sh，已由 mark-models.sh 重打安全补丁；
                     # 这里再全量同步可见层，确保 Box 商店/工具箱/热点/模型管理器图标一个不少。
                     sync_visible_apps
                     sh /home/tesla/mark-models.sh start
                     # 解除「必须挂 P 挡才能切换模型」限制（仅对模型管理器生效，不影响其它服务读真实挡位）
                     if [ -f /home/tesla/lv.real ] && [ -f /home/tesla/apviz-parkfree.sh ]; then
                       touch /home/tesla/apviz-allow-drive-switch
                       sh /home/tesla/apviz-parkfree.sh
                       echo "   已解除模型管理器 P 挡切换限制（删除 /home/tesla/apviz-allow-drive-switch 可恢复）"
                     fi
                     # 焕新 Model Y 必须订阅 Bayberry 适配源，否则只看到 MODEL_3 模型会提示「不适用于这个车型」
                     if grep -q '"car"[[:space:]]*:[[:space:]]*"MODEL_Y"' /home/thirdparty/apviz-models/data/state/state.json 2>/dev/null; then
                       sh /home/tesla/mark-models.sh subscribe https://github.com/rapRabbit/tesla-apviz-models-y >/dev/null 2>&1
                       echo "   已自动订阅焕新 Model Y 适配源（F1 RB22 / F1 SF-26 可选）"
                     fi
                   else echo "!! 安装未完成：安装包可能没下完整，再点一次「安装启动」会自动续传补齐"; fi
                 else echo "!! 缺少 /home/tesla/mark-models.sh，请先在网页端重新上传"; fi ;;
    usbroot)     echo ">> Root U 盘 / SSH 通道：当前已连通，属面板基础，无需安装；用面板「一键部署车机补丁包」更新车机端" ;;
    *)           echo "未知功能：$id"; echo "可选：$FEATURE_IDS"; return 1 ;;
  esac
  feature_status
}

feature_off(){
  id="$1"
  case "$id" in
    autoshift)   echo ">> 回退自动换挡仓库补丁（4 处）+ 关闭数据值"
                 o=$(apply_sites "$AUTOSHIFT_SITES" off) || { echo "$o"; return 1; }; echo "$o"
                 sdv GUI_autoshiftDR false; sdv VAPI_smartShiftStatus Disabled
                 mkdir -p "$FSTATE"; touch "$FSTATE/autoshift.off"
                 restart_ui_if_changed "$o" ;;
    fsdcontrol)  echo ">> 回退 FSD 控制权补丁（28 处，仅恢复本功能原厂字节）"
                 o=$(apply_sites "$FSDCONTROL_SITES" off) || { echo "$o"; return 1; }; echo "$o"
                 setall GUI_fsdControlEnabled false
                 restart_ui_if_changed "$o" ;;
    summon)      echo ">> 回退智能召唤仓库补丁（3 处，恢复原厂）"
                 o=$(apply_sites "$SUMMON_SITES" off) || { echo "$o"; return 1; }; echo "$o"
                 restart_ui_if_changed "$o" ;;
    theater)    echo ">> 回退行车观影 / 剧场补丁（12 处，仅恢复本功能原厂字节）"
                 o=$(apply_sites "$THEATER_SITES" off) || { echo "$o"; return 1; }; echo "$o"
                 restart_ui_if_changed "$o" ;;
    horn)        echo ">> 回退行车喇叭 / 自定义喇叭音效补丁（5 处，恢复原厂字节，不动其他补丁）"
                 o=$(apply_sites "$HORN_SITES" off) || { echo "$o"; return 1; }; echo "$o"
                 restart_ui_if_changed "$o" ;;
    livecam-car) echo ">> 回退车侧实时摄像头 8 处补丁 + 关闭动态值整组 + 恢复工厂门控"
                 apply_sites "$LIVECAM_GUI_SITES" off || return 1
                 apply_sites "$LIVECAM_SRV_SITES" off || return 1
                 for k in $CAMKEYS; do setall "$k" false; done
                 rm -f "$RDCAM" "$RDPHOTO" "$FSTATE/livecam-car.on"; touch "$FSTATE/livecam-car.off"
                 umount -l /etc/sv/hermes-livestream/run 2>/dev/null
                 umount -l /usr/tesla/UI/bin/QtCarServer 2>/dev/null
                 /sbin/sv restart hermes-livestream >/dev/null 2>&1 || true
                 /sbin/sv restart qtcar-carserver >/dev/null 2>&1 || true
                 /sbin/sv restart qtcar >/dev/null 2>&1 || true
                 sleep 10 ;;
    sentry)      echo ">> 关闭哨兵模式默认开启与摄像头侦测"
                 setall GUI_sentryModeDefaultRequest false
                 setall GUI_sentryModeCameraDetection false
                 rm -f "$FSTATE/sentry.on"
                 echo "   哨兵默认=$(dv GUI_sentryModeDefaultRequest) 摄像头侦测=$(dv GUI_sentryModeCameraDetection)" ;;
    wifihotspot) echo ">> 删除车机 WiFi 热点（自动停止 AP/DHCP 并撤销策略路由与 NAT）"
                 /bin/bash "$CTL" remove kaiser.wifihotspot || return 1
                 sync_visible_apps ;;
    livecam-own) echo ">> 手机端 mod，无车机可关闭项" ;;
    ipa)         echo ">> 手机端 IPA，无车机可关闭项" ;;
    hongguo)     echo ">> 删除红果短剧（自动备份）"; app_remove hongguo.drama ;;
    lanesmooth)  echo ">> 回退 SR 显示增强到原版"; apv_off ;;
    mgr)         echo ">> 停止车辆模型管理器并移除桌面图标（重启 UI 刷新）"
                 [ -f /home/tesla/mark-models.sh ] && sh /home/tesla/mark-models.sh stop
                 clean_webapps_overlay
                 rm -rf /usr/tesla/UI/assets/web-apps/tesla.apvizmodels
                 sv restart qtcar >/dev/null 2>&1; sleep 10 ;;
    usbroot)     echo "!! 面板基础通道不可删除（删除会导致网页端失联）"; return 1 ;;
    *)           echo "未知功能：$id"; return 1 ;;
  esac
  feature_status
}

# ---------- 安装 / 删除（应用仓库 + PlaidBox 官方安装卸载通道） ----------
installed_status(){
  echo "[应用安装状态] 源目录=$SRC 仓库=$REPO"
  for id in $APPIDS; do
    ins=NO; [ -d "$SRC/$id" ] && ins=YES
    rep=NO; [ -f "$REPO/$id.tar.gz" ] && rep=YES
    printf "  APPSTATE %-20s installed=%s repo=%s\n" "$id" "$ins" "$rep"
  done
  echo "[运行状态]"
  for g in appstore carplay hongguo highbeam livecam; do status_one "$g"; done
  apv_status
  feature_status
}

snapshot_one(){
  id="$1"
  [ -d "$SRC/$id" ] || return 1
  mkdir -p "$REPO"
  # 直接打成可再次侧载的官方 tpkg 结构，恢复时走 install-archive，自动写回 installed.json
  if tar -czf "$REPO/$id.tpkg.tar.gz" -C "$SRC" "$id" 2>/dev/null; then
    echo "  快照 $id -> $REPO/$id.tpkg.tar.gz"
    return 0
  fi
  echo "  快照 $id 失败"
  return 1
}

# 车辆模型管理器 register.sh 曾 rm -rf /run/thirdparty/web-apps 后叠挂空 bind，
# 产生 /thirdparty/web-apps//deleted 空层盖住 /usr/tesla/UI/assets/web-apps，
# 导致 Box 商店、工具箱等所有图标同时消失。此处只卸载这类异常叠挂层，
# 保留 PlaidBox 的 /run/appstore/merged-webapps 层，并把模型管理器图标直接落在可见层。
# 侧载图标的持久备份（不受上游 install.sh / PlaidBox sync 影响）
restore_sideload_icons(){
  STORE=/var/car-menu/sideload-icons
  mkdir -p "$WEBAPPS"
  [ -d "$STORE" ] || return 0
  for sd in "$STORE"/*/; do
    sid="$(basename "$sd")"
    [ -f "$sd/webapp.json" ] || continue
    [ -d "$WEBAPPS/$sid" ] && continue
    cp -a "$sd" "$WEBAPPS/$sid" 2>/dev/null || continue
    chmod -R a+rX "$WEBAPPS/$sid" 2>/dev/null
  done
  # 模型管理器图标若尚未进持久备份，直接从上游安装目录补
  if [ -d /home/thirdparty/apviz-models/webapp/tesla.apvizmodels ] &&
     [ ! -d "$WEBAPPS/tesla.apvizmodels" ]; then
    cp -a /home/thirdparty/apviz-models/webapp/tesla.apvizmodels "$WEBAPPS/tesla.apvizmodels" 2>/dev/null
    chmod -R a+rX "$WEBAPPS/tesla.apvizmodels" 2>/dev/null
  fi
  # 重启 UI / PlaidBox sync 后保证管理器补丁、双车型清单与进程都在
  if [ -f /home/thirdparty/apviz-models/scripts/start.sh ]; then
    [ -x /home/tesla/apviz-bin-patch.sh ] && sh /home/tesla/apviz-bin-patch.sh >/dev/null 2>&1
    [ -x /home/tesla/apviz-catalog-fix.sh ] && sh /home/tesla/apviz-catalog-fix.sh >/dev/null 2>&1
    pidof apviz-modelsd >/dev/null 2>&1 || sh /home/thirdparty/apviz-models/scripts/start.sh >/dev/null 2>&1
  fi
  return 0
}

clean_webapps_overlay(){
  n=0
  while [ "$n" -lt 8 ]; do
    top="$(awk '$5=="/usr/tesla/UI/assets/web-apps" {print}' /proc/self/mountinfo | tail -1)"
    [ -n "$top" ] || break
    r="$(echo "$top" | awk '{print $4}')"
    case "$r" in
      /appstore/merged-webapps) break ;;
      *thirdparty/web-apps*)
        umount -l /usr/tesla/UI/assets/web-apps 2>/dev/null || break
        n=$((n+1)) ;;
      *) break ;;
    esac
  done
  # 异常叠挂清理后，可见层可能被清空：按 PlaidBox merged 层全量补回商店/工具箱图标，
  # 再从持久备份补回侧载图标（WiFi 热点、车辆模型管理器），避免只补单个图标仍缺应用。
  if [ -d /run/appstore/merged-webapps ] && [ -d "$WEBAPPS" ]; then
    for vd in /run/appstore/merged-webapps/*/; do
      vid="$(basename "$vd")"
      [ -f "$vd/webapp.json" ] || continue
      [ -d "$WEBAPPS/$vid" ] && continue
      cp -a "$vd" "$WEBAPPS/$vid" 2>/dev/null || continue
      chmod -R a+rX "$WEBAPPS/$vid" 2>/dev/null
    done
  fi
  restore_sideload_icons
  [ "$n" -gt 0 ] && echo ">> 已清理 $n 层异常叠挂，并补回 Box 商店、工具箱与侧载图标"
  return 0
}

# PlaidBox sync 更新 /run/appstore/merged-webapps；多数情况下 /usr/tesla/UI/assets/web-apps
# 就是它的 bind mount（同一 inode）。此时绝不能对可见层做「先删后拷」或按 APPIDS 清理，
# 否则会把 Box 商店、工具箱和所有系统图标原地删光——这正是「安装模型管理器后图标全消失」的根因。
sync_visible_apps(){
  clean_webapps_overlay
  /bin/bash "$CTL" sync >/dev/null 2>&1
  clean_webapps_overlay
  MERGED=/run/appstore/merged-webapps
  mkdir -p "$WEBAPPS" "$MERGED"
  if [ "$(stat -c '%d:%i' "$WEBAPPS" 2>/dev/null)" = "$(stat -c '%d:%i' "$MERGED" 2>/dev/null)" ]; then
    # 同一目录：merged 层已经由 appstore-ctl sync 重建，只需补回侧载图标
    restore_sideload_icons
    /sbin/sv restart qtcar >/dev/null 2>&1
    return 0
  fi
  # 独立可见层：必须从 PlaidBox 生成的 merged 层同步（端口/config/bridge.js 才正确）
  for vd in "$MERGED"/*/; do
    vid="$(basename "$vd")"
    [ -f "$vd/webapp.json" ] || continue
    rm -rf "$WEBAPPS/$vid"
    cp -a "$vd" "$WEBAPPS/$vid" 2>/dev/null || continue
    chmod -R a+rX "$WEBAPPS/$vid" 2>/dev/null
  done
  for vd in "$WEBAPPS"/*/; do
    vid="$(basename "$vd")"
    [ -f "$MERGED/$vid/webapp.json" ] && continue
    case " $APPIDS kaiser.wifihotspot tesla.apvizmodels " in *" $vid "*) rm -rf "$vd" ;; esac
  done
  restore_sideload_icons
  # 只重启 QtCar 功能栏，不动 chromium-webapp-http 的活跃指针
  /sbin/sv restart qtcar >/dev/null 2>&1
}

repo_snapshot(){
  echo ">> 生成应用仓库快照（用于删掉后一键装回）"
  mkdir -p "$REPO"
  for id in $APPIDS; do snapshot_one "$id"; done
  echo ">> 仓库内容："
  ls -lh "$REPO"/*.tar.gz 2>/dev/null | sed 's/^/  /'
  installed_status
}

app_install(){
  id="$1"
  [ -n "$id" ] || { echo "用法：$0 install <应用ID>"; return 1; }
  if [ "$id" = "appstore.hub" ]; then
    echo ">> 商店主程序：启用 PlaidBox 商店"
    bash "$CTL" enable --force
    sync_visible_apps
    installed_status; return 0
  fi
  echo ">> 安装 $id"
  if [ -d "$SRC/$id" ]; then
    echo ">> 该应用已在车机上，执行同步 + 刷新功能栏"
    sync_visible_apps
    installed_status; return 0
  fi
  echo ">> 从 PlaidBox 商店目录安装（$id）..."
  out="$(bash "$CTL" install "{\"app_id\":\"$id\"}" 2>&1)"
  echo "$out" | tail -6
  if [ ! -d "$SRC/$id" ]; then
    echo ">> 商店通道未装成，改用本地离线快照恢复"
    if [ -f "$REPO/$id.tpkg.tar.gz" ]; then
      bash "$CTL" install-archive "$REPO/$id.tpkg.tar.gz" L4 true 2>&1 | tail -4
      [ -d "$SRC/$id" ] && echo ">> 快照恢复成功" || echo ">> 快照恢复失败"
    else
      echo ">> 仓库里没有 $id 的离线快照，无法安装（可先在车机商店里下载一次）"
    fi
  else
    echo ">> 商店安装成功"
  fi
  echo ">> 同步可见功能栏并刷新 UI（需 P 挡）"
  sync_visible_apps
  installed_status
}

app_remove(){
  id="$1"
  [ -n "$id" ] || { echo "用法：$0 remove <应用ID>"; return 1; }
  if [ "$id" = "appstore.hub" ]; then
    echo ">> 商店主程序不可卸载，改为关闭商店（恢复原厂挂载）"
    bash "$CTL" disable
    sync_visible_apps
    installed_status; return 0
  fi
  echo ">> 删除前先备份离线快照到 $REPO（装回时用 install $id）"
  mkdir -p "$REPO"
  snapshot_one "$id" || echo "  未安装或无需备份"
  echo ">> 调用 PlaidBox 官方卸载 $id ..."
  out="$(bash "$CTL" remove "$id" 2>&1)"
  echo "$out" | tail -6
  echo ">> 清理可见功能栏并刷新 UI（需 P 挡）"
  sync_visible_apps
  echo ">> 已删除；需要装回点「安装」或执行：$0 install $id"
  installed_status
}

# ---------- SR 显示增强 / 车道平滑 ----------
apv_layers(){
  awk -v t="$1" -v p="/car-menu/$2" '$5=="/var"{k++;v=$3} $5==t{n++;d[$3]=1;if($4!=p && $4!=p"//deleted")bad=1} END{if(k!=1||bad)exit 1;for(x in d)if(x!=v)exit 1;print n+0}' /proc/self/mountinfo
}
apv_pop(){
  n=$(apv_layers "$1" "$2") || return 1; left=$3
  while :; do
    test "$n" = "$left" || return 1
    test "$left" != 0 || return 0
    /bin/umount "$1" || return 1
    left=$((left-1)); n=$(apv_layers "$1" "$2") || return 1
  done
}
apv_clear(){
  na=$(apv_layers "$APVA" "$APVCA_NAME") || return 1
  nz=$(apv_layers "$APVZ" ap_visualization.patch) || return 1
  echo "  当前挂载层：lib=$na zip=$nz"
  apv_pop "$APVA" "$APVCA_NAME" "$na" && apv_pop "$APVZ" ap_visualization.patch "$nz" || return 1
  test "$(apv_layers "$APVA" "$APVCA_NAME")" = 0 && test "$(apv_layers "$APVZ" ap_visualization.patch)" = 0
}
apv_stock(){
  printf '%s %s\n' "$APV_ORIG_LIB" "$APVA" | sha256sum -c - >/dev/null 2>&1 &&
  printf '%s %s\n' "$APV_ORIG_ZIP" "$APVZ" | sha256sum -c - >/dev/null 2>&1
}
apv_hash_ok(){
  h=$(sha256sum "$1" 2>/dev/null | cut -d' ' -f1)
  for x in $2; do [ "$h" = "$x" ] && return 0; done
  return 1
}
apv_status(){
  li=NO; [ -f "$APVCA" ] && li=YES
  zi=NO; [ -f "$APVCZ" ] && zi=YES
  na=$(apv_layers "$APVA" "$APVCA_NAME" 2>/dev/null || echo BAD)
  nz=$(apv_layers "$APVZ" ap_visualization.patch 2>/dev/null || echo BAD)
  mo=NO; [ "$na" != 0 ] && [ "$na" != BAD ] && [ "$nz" != 0 ] && [ "$nz" != BAD ] && mo=YES
  sv=$(/sbin/sv status apviz 2>/dev/null | head -1)
  case "$sv" in run:*) sc=run;; *) sc=down;; esac
  echo "[SR显示增强 / 车道平滑] 固件 $(cat /etc/customer-version 2>/dev/null) / $(cat /etc/product-platform 2>/dev/null)"
  echo "  补丁产物：lib=$li zip=$zi  挂载层：lib=$na zip=$nz"
  echo "  apviz：$sv"
  echo "  当前生效库：$(sha256sum "$APVA" 2>/dev/null | cut -d' ' -f1 | cut -c1-12)…"
  echo "  APVSTATE installed=$([ "$li" = YES ] && [ "$zi" = YES ] && echo YES || echo NO) mounted=$mo svc=$sc"
}
apv_on(){
  echo ">> 安装 / 启用 SR 显示增强（车道平滑 + SR 显示增强包）"
  [ -f "$APVCA" ] && [ -f "$APVCZ" ] || { echo "缺少补丁产物：$APVCA / $APVCZ（先在网页端「安装」上传产物）"; apv_status; return 1; }
  echo "  校验产物哈希（允许官方 / 路口鸟瞰 / 本地复现三种等价产物）..."
  apv_hash_ok "$APVCA" "$APV_LIB_OK" || { echo "库哈希不符，仅适用 2026.26.200.11 INFOZ"; return 1; }
  apv_hash_ok "$APVCZ" "$APV_ZIP_OK" || { echo "资源包哈希不符，仅适用 2026.26.200.11 INFOZ"; return 1; }
  echo "  停 apviz 并逐层卸载旧挂载（禁止 umount -l / 禁止先 mv 覆盖）"
  /sbin/sv stop apviz >/dev/null 2>&1; sleep 2
  apv_clear || { echo "STOP：旧层未清净，已停止，未做任何改动"; /sbin/sv -w 15 start apviz >/dev/null 2>&1; return 1; }
  apv_stock || { echo "STOP：清完后不是原版基线，先查清，已停止"; /sbin/sv -w 15 start apviz >/dev/null 2>&1; return 1; }
  echo "  绑定补丁（库需 remount,bind,exec）"
  mount --bind "$APVCA" "$APVA" || { echo "绑定库失败"; return 1; }
  mount -o remount,bind,exec,nosuid,nodev "$APVA" || { echo "库 remount 失败"; return 1; }
  mount --bind "$APVCZ" "$APVZ" || { echo "绑定资源包失败"; return 1; }
  echo "  重启 apviz 并核对"
  /sbin/sv -w 15 restart apviz >/dev/null 2>&1 || /sbin/sv -w 15 start apviz >/dev/null 2>&1
  sleep 4
  mkdir -p "$FSTATE"
  rm -f "$FSTATE/lanesmooth.off"
  touch "$FSTATE/lanesmooth.on"
  sha256sum "$APVA" "$APVZ"
  /sbin/sv status apviz
  apv_status
}
apv_off(){
  echo ">> 删除 / 停用 SR 显示增强，回退原版"
  /sbin/sv stop apviz >/dev/null 2>&1; sleep 2
  apv_clear || { echo "STOP：挂载清理失败，保留现状"; return 1; }
  apv_stock || { echo "STOP：回退后不是原版哈希，请检查"; return 1; }
  /sbin/sv -w 15 start apviz >/dev/null 2>&1; sleep 4
  mkdir -p "$FSTATE"
  rm -f "$FSTATE/lanesmooth.on"
  touch "$FSTATE/lanesmooth.off"
  /sbin/sv status apviz
  echo ">> 已回退原版（补丁产物保留在 /var/car-menu，点「安装」可再次启用）"
  apv_status
}

icon_set(){
  id="$1"; act="$2"
  w="/opt/games/usr/appstore/webapps/$id/webapp.json"
  [ -f "$w" ] || { echo "找不到 $w（该应用没有功能栏图标）"; return 1; }
  mkdir -p /var/tmp/mark-apps-icon-backups
  cp "$w" "/var/tmp/mark-apps-icon-backups/$id.webapp.json.bak" 2>/dev/null || true
  if [ "$act" = "show" ]; then
    sed -i 's/"showInLauncher": false/"showInLauncher": true/' "$w"
  else
    sed -i 's/"showInLauncher": true/"showInLauncher": false/' "$w"
  fi
  echo ">> $id 图标 -> $act，同步并刷新车机功能栏 ..."
  bash "$CTL" sync 2>&1 | tail -2
  bash "$CTL" reload-ui 2>&1 | tail -2
  echo ">> 完成（需 P 挡；若图标未变，点面板「重启车机 UI」）"
}

case "${1:-status}" in
  status|all) status_all ;;
  apps)       apps_status ;;
  installed)  installed_status ;;
  repo)       repo_snapshot; apv_status ;;
  install)    app_install "${2:-}" ;;
  remove|uninstall|delete) app_remove "${2:-}" ;;
  apviz|sr|lanesmooth)
    case "${2:-status}" in
      on|install)   apv_on ;;
      off|remove)   apv_off ;;
      files)
        ls -lh "$APVCA" "$APVCZ" 2>/dev/null
        echo "期望 lib=$APV_NEW_LIB zip=$APV_NEW_ZIP"
        for f in "$APVCA" "$APVCZ"; do [ -f "$f" ] && echo "实际 $(sha256sum "$f" | cut -d' ' -f1)  $f"; done
        apv_hash_ok "$APVCA" "$APV_LIB_OK" && echo "库校验 OK" || echo "库校验不符"
        apv_hash_ok "$APVCZ" "$APV_ZIP_OK" && echo "资源包校验 OK" || echo "资源包校验不符"
        ;;
      *)            apv_status ;;
    esac ;;
  feature)
    case "${3:-status}" in
      on|install)        feature_on "${2:-}" ;;
      off|remove|delete) feature_off "${2:-}" ;;
      status)            feature_status ;;
      *) echo "用法: sh mark-apps.sh feature <功能ID> on|off|status"; echo "可选: $FEATURE_IDS" ;;
    esac ;;
  icon)       icon_set "${2:-}" "${3:-show}" ;;

  appstore)
    case "${2:-status}" in
      on)     echo ">> 启用应用商店"; bash "$CTL" enable --force
              if bash "$CTL" check-park >/dev/null 2>&1; then
                bash "$CTL" reload-ui || true
              else
                echo "   （当前非 P 档，暂不刷新车机桌面；驻车后点「刷新 UI/图标」）"
              fi ;;
      off)    echo ">> 关闭应用商店（恢复原厂挂载）"; bash "$CTL" disable ;;
      sync)   echo ">> 同步应用与图标"; bash "$CTL" sync ;;
      reload) echo ">> 刷新车机 UI（需 P 挡）"; bash "$CTL" reload-ui ;;
      boot)   echo ">> 开机自启恢复"; bash "$CTL" boot-enable ;;
      *)      status_one appstore ;;
    esac ;;

  carplay)
    case "${2:-status}" in
      on)
        if [ ! -x "$AP/restart_media.sh" ]; then
          echo ">> /tmp 已清空，从 $TAR 重新部署 CarPlay ..."
          tar -xzf "$TAR" -C /tmp || { echo "部署包解压失败"; exit 1; }
        fi
        echo ">> 重启 QtCar 后拉起 AllPlay ..."
        /sbin/sv restart qtcar; sleep 20
        "$AP/restart_media.sh"
        echo ">> 完成，车机应用栏应出现 AllPlay 图标"
        ;;
      off)
        echo ">> 停止 CarPlay 并刷新 UI ..."
        for n in carplay-supervisor carplay-allplay carplay-view allplay-rootd allplay-usb; do pkill -f "$n" 2>/dev/null || true; done
        sleep 2; /sbin/sv restart qtcar
        ;;
      cast)
        echo ">> 投屏 / 播放器模式（把手机的视频 / 画面投到车机 AllPlay 上当播放器）"
        carplay_up || { echo "AllPlay 没在运行，请先点「一键修复 AllPlay」"; exit 1; }
        "$AP/bin/allplay-rootd" --request hotspot on >/dev/null 2>&1 || true
        "$AP/bin/allplay-rootd" --request sim-share on >/dev/null 2>&1 || true
        if command -v socat >/dev/null 2>&1 && [ -S /run/allplay-rootd.sock ]; then
          printf 'discover' | socat -t 2 - UNIX-SENDTO:/run/allplay-rootd.sock >/dev/null 2>&1 || true
        fi
        hip=$(awk 'NR==1{print $4}' /run/allplay-rootd.hotspot 2>/dev/null)
        echo "  车机热点 IP：${hip:-未读到}（手机先连这个 Wi-Fi 热点，名称见 /run/allplay-rootd.hotspot）"
        echo "  投屏设备：AllPlay · DLNA / UPnP MediaRenderer（AllPlay/MediaRenderer/1/）"
        echo "  手机端：用支持 DLNA 投屏的 App 选「AllPlay」，把视频 / 图片 / 音乐推到车机 CarPlay 画面播放，需 P 挡"
        echo "  注意：iPhone 的「屏幕镜像」走 AirPlay，不是这个通道；AllPlay 内置的是 DLNA 媒体播放器 + CarPlay 画面"
        echo "  监听端口："
        ss -lntp 2>/dev/null | grep carplay-allplay | sed 's/^/    /'
        status_one carplay
        ;;
      fix)
        echo ">> 一键修复 AllPlay（配对不上 / 取消配对无反应 / 热点共享超时 / 一直等待连接）"
        echo "   修复前：进程=$(carplay_up && echo 在 || echo 不在) 配对控制socket=$([ -S /run/allplay-rootd.pairing ] && echo 在 || echo 缺失)"
        for n in carplay-supervisor carplay-allplay carplay-view allplay-rootd allplay-usb; do pkill -f "$n" 2>/dev/null || true; done
        sleep 3
        rm -f /run/allplay-rootd.sock /run/allplay-rootd.pairing /run/allplay-rootd.lock \
              /run/allplay-rootd.mfi /run/allplay-rootd.sim-info /run/allplay-rootd.adapter \
              /run/allplay-rootd.devices /run/allplay-rootd.hotspot /run/allplay-rootd.state \
              /run/allplay-rootd.sim-share.rules /run/allplay-usb.lock
        # 车机身份保留，只清掉上一台手机的配对凭据
        rm -f "$AP/phone-state/controller_id" "$AP/phone-state/controller_ltpk"
        [ -f "$TAR" ] || { echo "!! 找不到部署包 $TAR，无法修复"; exit 1; }
        echo ">> 全新解包 $TAR（旧 rootd 二进制已被覆盖成 deleted，必须重装）"
        # 关键：先卸掉指向已删除目录的旧 overlay，否则图标消失、rootd 会一直重试挂载失败
        if mountpoint -q /usr/tesla/UI/apps 2>/dev/null; then
          echo ">> 卸载旧的 AllPlayView overlay"
          umount /usr/tesla/UI/apps 2>/dev/null || umount -l /usr/tesla/UI/apps 2>/dev/null || true
        fi
        rm -rf "$AP"; tar -xzf "$TAR" -C /tmp || { echo "!! 解包失败"; exit 1; }
        chown -R 0:0 "$AP"; mkdir -p "$AP/phone-state"
        chown -R tesla:tesla "$AP/phone-state"; chmod 700 "$AP/phone-state"
        echo ">> 重启车机 UI（需 P 挡，约 15 秒）..."; /sbin/sv restart qtcar; sleep 15
        echo ">> 拉起 AllPlay ..."
        "$AP/restart_media.sh" || { echo ">> 首次启动未成功，5 秒后重试"; sleep 5; "$AP/restart_media.sh"; }
        sleep 3
        # 唤醒 rootd 控制/配对服务：设置页按钮、热点共享 SIM、蓝牙广告都走这个通道
        "$AP/bin/allplay-rootd" --request bluetooth on >/dev/null 2>&1 || true
        "$AP/bin/allplay-rootd" --request sim-share on >/dev/null 2>&1 || true
        if command -v socat >/dev/null 2>&1 && [ -S /run/allplay-rootd.sock ]; then
          oldmac=$(awk 'NR==1{print $2}' /run/allplay-rootd.devices 2>/dev/null)
          [ -n "$oldmac" ] && printf 'forget %s' "$oldmac" | socat -t 2 - UNIX-SENDTO:/run/allplay-rootd.sock >/dev/null 2>&1
          printf 'discover' | socat -t 2 - UNIX-SENDTO:/run/allplay-rootd.sock >/dev/null 2>&1
          echo ">> 已唤醒蓝牙广告 / 配对服务并清掉旧手机绑定"
        fi
        echo "== 修复后检查 =="
        [ -S /run/allplay-rootd.pairing ] && echo "配对控制 socket：已恢复（取消配对 / 开关按钮可用）" || echo "配对控制 socket：仍缺失"
        [ -S /run/allplay-rootd.sock ] && echo "rootd 控制 socket：正常（设置页开关 / 热点共享可用）" || echo "rootd 控制 socket：缺失"
        [ -d /usr/tesla/UI/apps/AllPlayView ] && echo "AllPlay 图标：已装回（车机应用栏可见）" || echo "AllPlay 图标：仍缺失"
        ss -ltn 2>/dev/null | grep -q ':7000 ' && echo "CarPlay 7000 端口：监听中" || echo "CarPlay 7000 端口：未监听"
        rp=$(pidof allplay-rootd 2>/dev/null | head -1)
        [ -n "$rp" ] && echo "rootd 可执行文件：$(readlink /proc/$rp/exe)"
        status_one carplay
        echo ">> 手机端若还留着旧车，请到 iPhone 设置 > 通用 > CarPlay 车载 / 蓝牙 里忽略本车，再重新配对"
        ;;
      *) status_one carplay ;;
    esac ;;

  hongguo)
    case "${2:-status}" in
      on)
        echo ">> 打开红果顶栏手势优化"
        bash "$CTL" sync >/dev/null 2>&1 || true
        sh "$GEST" apply 2>/dev/null || true
        sdv MUSIC_appDismissGestureEnabled false
        echo THAWED > /sys/fs/cgroup/freezer/chromium/freezer.state 2>/dev/null || true
        /sbin/sv start chromium-webapp-http 2>/dev/null || true
        status_one hongguo
        ;;
      off)
        echo ">> 恢复红果原厂下滑关闭手势"
        sh "$GEST" restore 2>/dev/null || true
        status_one hongguo
        ;;
      *) status_one hongguo ;;
    esac ;;

  highbeam)
    case "${2:-status}" in
      on|off) echo ">> 远光灯 -> ${2}"; sh "$HB" "$2" 2>/dev/null || sdv GUI_autoHiLoBeamOnRequest "$2"; status_one highbeam ;;
      *) status_one highbeam ;;
    esac ;;

  livecam)
    case "${2:-status}" in
      on|off)
        v=false; [ "$2" = "on" ] && v=true
        echo ">> 实时摄像头动态值 -> $v"
        mkdir -p /tmp/dashcam
        mkdir -p "$FSTATE"
        if [ "$v" = true ]; then
          printf '\n' > "$RDCAM"; chown tesla:tesla "$RDCAM" 2>/dev/null; chmod 770 "$RDCAM" 2>/dev/null
          rm -f "$FSTATE/livecam-car.off"
        else
          rm -f "$RDCAM"; touch "$FSTATE/livecam-car.off"
        fi
        for k in $CAMKEYS; do setall "$k" "$v"; done
        status_one livecam
        ;;
      *) status_one livecam ;;
    esac ;;

  icons)
    echo ">> 一键刷新应用/图标（同步 + 补回侧载图标 + 重载 UI）"
    sync_visible_apps
    ;;

  ui)
    echo ">> 重启车机 UI (QtCar)"
    /sbin/sv restart qtcar
    ;;

  restore)
    echo ">> 重启后一键恢复：应用商店自启 + 补丁 + 手势 + 服务"
    bash "$CTL" boot-enable 2>&1 | tail -3
    sh /home/tesla/autorestore.sh 2>&1 | tail -5
    sh "$GEST" apply 2>/dev/null || true
    sdv MUSIC_appDismissGestureEnabled false
    echo THAWED > /sys/fs/cgroup/freezer/chromium/freezer.state 2>/dev/null || true
    /sbin/sv start chromium-webapp-http 2>/dev/null || true
    status_all
    ;;

  *)
    echo "用法: sh mark-apps.sh [status|apps|installed|repo|install <应用ID>|remove <应用ID>|feature <功能ID> on|off|status|apviz on|off|status|files|icon <应用ID> show|hide|appstore on|off|sync|reload|boot|carplay on|off|fix|cast|hongguo on|off|highbeam on|off|livecam on|off|icons|ui|restore]"
    ;;
esac
