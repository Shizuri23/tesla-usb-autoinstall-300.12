#!/bin/sh
# tesla-autoinstall · PlaidBox（Box 商店）改装车机离线一键安装
# 由 U 盘 N-2 扇区 REMOVE_CMD 触发：U 盘上 /mnt/usb/t/ 会被拷到 /home/tesla/u/ 后执行本脚本。
# 幂等：每一步完成写 state/<step>.done；中途黑屏/重启/拔出 U 盘，下次插拔 U 盘从断点续装；
# 全部装完后每次插拔 U 盘只做「恢复」（autorestore.sh），代替在线的 fixip U 盘。
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export PATH
D=/home/tesla/u
S=$D/state
LOG=$D/install.log
mkdir -p "$D"
[ -f "$LOG" ] && [ "$(wc -c < "$LOG" 2>/dev/null || echo 0)" -gt 1048576 ] && mv -f "$LOG" "$LOG.1"
exec >> "$LOG" 2>&1

# 部分车机（如 2026.26.300.12）没有 /var/tmp：优先用它，缺失/不可写时回退到 /tmp
LOCK_DIR=/var/tmp
[ -d "$LOCK_DIR" ] || mkdir -p "$LOCK_DIR" 2>/dev/null || true
[ -d "$LOCK_DIR" ] || LOCK_DIR=/tmp
LOCK=$LOCK_DIR/usb-install.lock
if ! : > "$LOCK" 2>/dev/null; then
  LOCK_DIR=/tmp; LOCK=$LOCK_DIR/usb-install.lock
  : > "$LOCK" 2>/dev/null || true
fi
ln -sf "$LOG" "$LOCK_DIR/usb-install.log" 2>/dev/null || ln -sf "$LOG" /tmp/usb-install.log 2>/dev/null || true

log(){ echo "$(date '+%m-%d %H:%M:%S') $*"; }

# 同一时间只跑一个实例（车机没装 flock 时不做互斥，不阻塞安装）
# 注意：旧版曾把 fd 9 泄漏给 apviz-modelsd 等常驻子进程导致锁永不释放；
# 若 PID 文件不是正在跑的 run.sh，则先删旧锁换新 inode，并对后台调用关闭 fd 9（9>&-）。
LOCK_PID=$LOCK_DIR/usb-install.pid
_old_pid=$(cat "$LOCK_PID" 2>/dev/null || true)
_real_busy=0
if [ -n "$_old_pid" ] && [ "$_old_pid" != "$$" ] && kill -0 "$_old_pid" 2>/dev/null; then
  case "$(tr '\0' ' ' < "/proc/$_old_pid/cmdline" 2>/dev/null)" in
    *run.sh*) _real_busy=1 ;;
  esac
fi
[ "$_real_busy" = 0 ] && rm -f "$LOCK" 2>/dev/null || true
exec 9>"$LOCK"
if command -v flock >/dev/null 2>&1; then
  flock -n 9 || { log "已有安装进程在运行，跳过本次触发"; exit 0; }
fi
echo "$$" > "$LOCK_PID" 2>/dev/null || true
trap 'rm -f "$LOCK_PID" 2>/dev/null || true' EXIT

if [ "$(id -u)" != 0 ]; then log "!! 需要 root 运行"; exit 3; fi
CTL=/opt/games/usr/appstore/bin/appstore-ctl.sh
if [ ! -f "$CTL" ]; then
  log "!! 未找到 PlaidBox 商店（$CTL）：这台车不是 Box 商店改装车机，退出"
  exit 2
fi

mkdir -p "$S"
FEATS=$S/features
[ -f "$FEATS" ] || : > "$FEATS"
MARK=/home/tesla/mark-apps.sh
MM=/home/thirdparty/apviz-models

# 配置（U 盘上的 t/config，拷到 /home/tesla/u/config，可按需修改）
CAR=auto; INCLUDE_GROK=0; INCLUDE_SR=0
INCLUDE_MODELS=1; INCLUDE_ALLPLAY=1; INCLUDE_STORE=1; INCLUDE_EAP_30012=1
[ -f "$D/config" ] && . "$D/config"

# AllPlay 部署包：300.12 用专用构建（Build ID 不同），其余用 200.11 构建
allplay_tar(){
  case "$(cat /etc/customer-version 2>/dev/null)" in
    *300.12*) [ -f /var/car-menu/allplay-tesla-deploy-300.12.tar.gz ] && { echo /var/car-menu/allplay-tesla-deploy-300.12.tar.gz; return; } ;;
  esac
  echo /var/car-menu/allplay-tesla-deploy.tar.gz
}

# FSD 控制权（fsdcontrol）已从本工具移除：该补丁会导致 AP 无法使用。
# 旧版装过的车机这里自动回退为原厂字节，并从功能清单里去掉。
if { [ -f "$FEATS" ] && grep -qw fsdcontrol "$FEATS" 2>/dev/null; } || [ -f "$S/feat-fsdcontrol.done" ]; then
  log ">>> 检测到旧版 FSD 控制权补丁（会影响 AP）→ 回退为原厂字节"
  [ -f "$MARK" ] && sh "$MARK" feature fsdcontrol off 2>&1 | tail -6
  sed -i '/fsdcontrol/d' "$FEATS" 2>/dev/null || true
  rm -f "$S/feat-fsdcontrol.done" "$S/feat-fsdcontrol.fail"
  touch "$S/feat-fsdcontrol.removed"
fi

add_feat(){ grep -qw "$1" "$FEATS" 2>/dev/null || echo "$1" >> "$FEATS"; }
setall(){ dbus-send --system --print-reply --dest=com.tesla.CenterDisplayDbus /LocalDataValue com.tesla.LocalDataValue.DataSetValueRequest string:"$1" variant:boolean:"$2" >/dev/null 2>&1; /usr/local/bin/sdv "$1" "$2" >/dev/null 2>&1; }
sdv(){ /usr/local/bin/sdv "$@" >/dev/null 2>&1 || true; }

# Grok：只有车机能连到 Mac 的 Tailscale 地址时才启用（否则保持原厂语音不动）
grok_try(){
  [ "$INCLUDE_GROK" = 1 ] || return 0
  [ -f "$S/grok.on" ] && return 0
  [ -f /var/etc/grok-gw/sandbox-car-assist.vars ] || return 0
  if ping -c 1 -W 2 100.72.132.57 >/dev/null 2>&1; then
    log "Grok: 100.72.132.57 可达 → 启用车机 Grok 后端"
    # 拷贝覆盖，不要 bind 挂载（bind 后 PlaidBox 同步 sandbox-vars 会 EBUSY 中止 → 商店/网页应用全挂）
    grep -q " /etc/sandbox.d/vars/car-assist.vars " /proc/mounts 2>/dev/null && umount -l /etc/sandbox.d/vars/car-assist.vars 2>/dev/null
    [ -d /etc/sandbox.d/vars ] && cp -f /var/etc/grok-gw/sandbox-car-assist.vars /etc/sandbox.d/vars/car-assist.vars 2>/dev/null && chmod 644 /etc/sandbox.d/vars/car-assist.vars 2>/dev/null
    [ -f /var/etc/features/grok ] || touch /var/etc/features/grok
    for k in FEATURE_enableGrokEarlyAccess FEATURE_enableGrokForcedOverride GUI_featureGrokEnabled GUI_wakeWordEnabled; do sdv "$k" true; done
    touch "$S/grok.on"
    add_feat grok
    log "Grok: 已启用"
  else
    log "Grok: 连不上 100.72.132.57（车机需先连 Tailscale 到 Mac 的 tailnet），本次跳过，之后每次触发会自动重试"
  fi
}

# ---------- 渲染模式：models(自定义车模，默认) / sr(SR 显示增强) ----------
# 两者共用 /usr/tesla/UI/assets/ap_visualization.zip，同一时间只能生效一个。
want_mode(){ if [ "$INCLUDE_SR" = 1 ]; then echo sr; elif [ "$INCLUDE_MODELS" = 1 ]; then echo models; else echo none; fi; }
umount_all(){ # 逐层卸载某挂载点（最多 8 层）
  i=0; while grep -q " $1 " /proc/mounts 2>/dev/null && [ "$i" -lt 8 ]; do umount "$1" 2>/dev/null || break; i=$((i+1)); done
}
to_sr(){
  log "  切换 → SR 显示增强"
  [ -f "$MM/scripts/stop.sh" ] && sh "$MM/scripts/stop.sh" >/dev/null 2>&1 || true
  /sbin/sv stop apviz >/dev/null 2>&1 || true; sleep 2
  # 卸掉模型管理器留在 zip / lib 上的挂载层（来源不是 /var/car-menu/*.patch）
  umount_all /usr/tesla/UI/assets/ap_visualization.zip
  umount_all /usr/tesla/UI/lib/libApVizGodot.so.1.0.0
  sh "$MARK" apviz on
}
to_models(){
  log "  切换 → 自定义车模"
  sh "$MARK" apviz off >/dev/null 2>&1 || true
  [ -f "$MM/scripts/start.sh" ] && sh "$MM/scripts/start.sh" 2>&1 | tail -2
}

log "===== usb-autoinstall 触发 $(date) ====="
log "固件 $(cat /etc/customer-version 2>/dev/null) 平台 $(cat /etc/product-platform 2>/dev/null) 车型 $(cat /var/etc/modeltype 2>/dev/null)"

# ---------- U 盘负载更新：自动释放新 core、重试失败功能、更新 AllPlay ----------
CORE_SIG=$( { cksum "$D/core.tar.gz" 2>/dev/null || wc -c < "$D/core.tar.gz" 2>/dev/null; } | awk '{print $1":"$2}' )
[ -n "$CORE_SIG" ] || CORE_SIG=none
if [ "$(cat "$S/core.sig" 2>/dev/null)" != "$CORE_SIG" ]; then
  if [ -f "$S/core.sig" ] || [ -f "$S/installed.done" ]; then
    log ">>> 检测到 U 盘负载更新 → 重新释放 core、重试失败功能、更新 AllPlay"
    tar -xzf "$D/core.tar.gz" -C / >> "$LOG" 2>&1 && log "  core 更新 ok" || log "  !! core 更新失败"
    chmod 755 /home/tesla/*.sh /home/tesla/patches/* 2>/dev/null || true
    rm -f "$S"/feat-*.fail "$S/03_features.done" "$S/05_allplay.done" "$S/07_persist.done" "$S/installed.done"
  fi
  echo "$CORE_SIG" > "$S/core.sig" 2>/dev/null || true
fi

# ---------- 已全部装完 → 只恢复 ----------
if [ -f "$S/installed.done" ]; then
  want=$(want_mode); cur=$(cat "$S/mode" 2>/dev/null)
  if [ -n "$want" ] && [ "$want" != none ] && [ -f "$S/mode" ] && [ "$want" != "$cur" ]; then
    log "配置变化：渲染模式 $cur → $want"
    if [ "$want" = sr ]; then to_sr; else to_models; fi
    echo "$want" > "$S/mode"
  fi
  log "已安装完成 → 执行恢复（autorestore）"
  grok_try
  [ -f /home/tesla/autorestore.sh ] && sh /home/tesla/autorestore.sh 9>&-
  [ -f /home/tesla/eap-30012.sh ] && sh /home/tesla/eap-30012.sh status 2>&1
  exit 0
fi

# ---------- 01 释放负载 ----------
if [ ! -f "$S/01_extract.done" ]; then
  log ">>> [01] 释放安装负载到车机"
  mkdir -p /home/tesla /var/car-menu "$MM"
  tar -xzf "$D/core.tar.gz" -C / && log "  core ok" || log "  !! core 解包失败"
  tar -xzf "$D/apviz-models.tar.gz" -C /home/thirdparty && log "  apviz-models ok" || log "  !! 模型管理器解包失败"
  if [ "$INCLUDE_GROK" = 1 ] && [ -f "$D/grok-gw.tar.gz" ]; then
    mkdir -p /var/etc
    tar -xzf "$D/grok-gw.tar.gz" -C /var/etc && log "  grok-gw ok" || log "  !! grok-gw 解包失败"
    rm -rf /var/etc/grok-gw/svc/supervise 2>/dev/null || true
    chmod 600 /var/etc/grok-gw/server.key 2>/dev/null || true
  fi
  if [ -d "$D/packs" ]; then
    mkdir -p "$MM/data/packs"
    cp -f "$D"/packs/* "$MM/data/packs/" 2>/dev/null && log "  pack ok"
  fi
  chmod 755 /home/tesla/*.sh /home/tesla/lockmodel/* /home/tesla/patches/* 2>/dev/null || true
  chmod 755 "$MM"/scripts/*.sh "$MM"/bin/apviz-modelsd 2>/dev/null || true
  chmod 600 /var/etc/grok-gw/server.key 2>/dev/null || true
  mkdir -p /var/car-menu/feature-state /var/car-menu/sideload-icons
  sync
  touch "$S/01_extract.done"
fi

# ---------- 02 PlaidBox 商店 + 离线应用包 ----------
if [ ! -f "$S/02_store.done" ]; then
  log ">>> [02] PlaidBox 商店启用 + 离线应用包"
  bash "$CTL" boot-enable 2>&1 | tail -2
  bash "$CTL" enable --force 2>&1 | tail -2
  if [ "$INCLUDE_STORE" = 1 ]; then
    for p in "$D"/pkgs/*.tpkg.tar.gz; do
      [ -f "$p" ] || continue
      b=$(basename "$p")
      id=$(echo "$b" | sed 's/-[0-9][0-9.]*\.tpkg\.tar\.gz$//')
      if [ -d "/opt/games/usr/appstore/webapps/$id" ]; then log "  已装 $id，跳过"; continue; fi
      log "  安装 $id（$b）"
      bash "$CTL" install-archive "$p" L4 true 2>&1 | tail -4
      sleep 1
      if [ -d "/opt/games/usr/appstore/webapps/$id" ]; then log "  OK $id"; else log "  !! $id 安装失败"; fi
    done
    bash "$CTL" sync 2>&1 | tail -2
  fi
  touch "$S/02_store.done"
fi

# ---------- 03 功能补丁 ----------
if [ ! -f "$S/03_features.done" ]; then
  log ">>> [03] 功能补丁（自动换挡 / 召唤 / 摄像头 / 哨兵 / 观影 / 喇叭 / 远光灯）"
  # 预生成 /var/car-menu 下的补丁副本（之后按原厂字节逐点校验再刷入，不匹配自动跳过）
  for pair in "/usr/tesla/UI/lib/libQtCarGUI.so.1.0.0:libGUI" "/usr/tesla/UI/lib/libQtCarVAPI.so.1.0.0:libVAPI" "/usr/tesla/UI/lib/libQtCarUtils.so.1.0.0:libUtils" "/usr/tesla/UI/bin/QtCarServer:QtCarServer"; do
    src=${pair%%:*}; nm=${pair##*:}
    if [ ! -f "/var/car-menu/$nm.patch" ]; then
      cp -a "$src" "/var/car-menu/$nm.patch" 2>/dev/null && log "  已生成补丁副本 $nm.patch" || log "  !! 无法生成 $nm.patch"
    fi
  done
  # 注意：fsdcontrol（FSD 控制权）已移除 —— 实测会导致 AP 无法使用，不再安装
  FT="autoshift summon sentry theater horn livecam-car"
  for f in $FT; do
    if [ -f "$S/feat-$f.done" ]; then log "  $f 已完成"; add_feat "$f"; continue; fi
    if [ -f "$S/feat-$f.fail" ]; then log "  $f 之前失败已跳过"; continue; fi
    log "  --- feature $f on ---"
    out=$(sh "$MARK" feature "$f" on 2>&1)
    echo "$out"
    case "$out" in
      *"!!"*|*"已取消"*|*"未知功能"*)
        log "  !! $f 未成功（可能固件不匹配，已跳过，不影响其它功能）"
        touch "$S/feat-$f.fail"
        continue ;;
    esac
    touch "$S/feat-$f.done"
    add_feat "$f"
    log "  OK $f"
  done
  # 远光灯（仅数据值）
  if [ ! -f "$S/feat-highbeam.done" ] && [ ! -f "$S/feat-highbeam.fail" ]; then
    if sh "$MARK" highbeam on >/dev/null 2>&1; then
      touch "$S/feat-highbeam.done"; add_feat highbeam; log "  OK highbeam"
    else
      touch "$S/feat-highbeam.fail"; log "  !! highbeam 未成功"
    fi
  fi
  touch "$S/03_features.done"
fi

# ---------- 04 车辆模型管理器 / SR 显示增强 ----------
if ( [ "$INCLUDE_MODELS" = 1 ] || [ "$INCLUDE_SR" = 1 ] ) && [ ! -f "$S/04_models.done" ]; then
  log ">>> [04] 车辆模型管理器 / SR 显示增强"
  if [ -f "$MM/scripts/start.sh" ]; then
    MT=$(cat /var/etc/modeltype 2>/dev/null)
    case "$CAR" in
      MODEL_3|MODEL_Y) c=$CAR ;;
      *) case "$MT" in *3*) c=MODEL_3 ;; *) c=MODEL_Y ;; esac ;;
    esac
    log "  车型标识=$MT → 模型分类 $c"
    if [ "$INCLUDE_SR" = 1 ]; then
      # SR 模式：车模管理器照装但不激活车模（与 SR 共用 ap_visualization.zip）
      if [ -f "$MM/data/state/state.json" ]; then
        sed -i -E 's/"active"[[:space:]]*:[[:space:]]*"[^"]*"/"active":""/; s/"content"[[:space:]]*:[[:space:]]*"[^"]*"/"content":""/' "$MM/data/state/state.json"
      fi
    elif [ -f "$MM/data/state/state.json" ]; then
      if [ "$c" = MODEL_3 ]; then
        # Model 3 车机：离线包里的车模都是 Model Y 专用，先停用自定义模型，只保留管理器与分类
        sed -i -E 's/"car"[[:space:]]*:[[:space:]]*"[A-Z0-9_]*"/"car":"MODEL_3"/; s/"active"[[:space:]]*:[[:space:]]*"[^"]*"/"active":""/; s/"content"[[:space:]]*:[[:space:]]*"[^"]*"/"content":""/' "$MM/data/state/state.json"
      else
        sed -i -E 's/"car"[[:space:]]*:[[:space:]]*"[A-Z0-9_]*"/"car":"MODEL_Y"/' "$MM/data/state/state.json"
      fi
    fi
    sh /home/tesla/apviz-bin-patch.sh 2>&1 | tail -2
    sh /home/tesla/mark-models.sh car "$c" 2>&1 | tail -3
    sh /home/tesla/apviz-catalog-fix.sh 2>&1 | tail -1
    sh /home/tesla/mark-models.sh register --no-restart 2>&1 | tail -1
    touch /home/tesla/apviz-allow-drive-switch
    sh /home/tesla/apviz-parkfree.sh 2>&1 | tail -1
    sh /home/tesla/apviz-lock-model.sh 2>&1 | tail -1
    mkdir -p /service/apviz-keepalive
    printf '#!/bin/sh\nexec /bin/sh /home/tesla/apviz-keepalive.sh\n' > /service/apviz-keepalive/run
    chmod 755 /service/apviz-keepalive/run
    /sbin/sv start apviz-keepalive >/dev/null 2>&1 || true
    if [ "$INCLUDE_SR" = 1 ]; then
      echo sr > "$S/mode"
      to_sr
    else
      sh "$MM/scripts/start.sh" 2>&1 | tail -2
      sleep 2
      echo models > "$S/mode"
      log "  模型管理器进程：$(pidof apviz-modelsd >/dev/null 2>&1 && echo 运行中 || echo 未运行)"
    fi
  elif [ "$INCLUDE_SR" = 1 ]; then
    log "  !! 模型管理器文件缺失（SR 产物已到位，直接启用 SR）"
    echo sr > "$S/mode"
    to_sr
  else
    log "  !! 模型管理器文件缺失"
  fi
  touch "$S/04_models.done"
fi

# ---------- 05 AllPlay 无线 CarPlay ----------
if [ "$INCLUDE_ALLPLAY" = 1 ] && [ ! -f "$S/05_allplay.done" ]; then
  log ">>> [05] AllPlay 无线 CarPlay"
  APT=$(allplay_tar)
  if [ -f "$APT" ]; then
    log "  AllPlay 部署包：$(basename "$APT")"
    mkdir -p /sys/fs/cgroup/memory/allplay
    echo 2147483648 > /sys/fs/cgroup/memory/allplay/memory.memsw.limit_in_bytes 2>/dev/null
    echo 2147483648 > /sys/fs/cgroup/memory/allplay/memory.limit_in_bytes 2>/dev/null
    echo $$ > /sys/fs/cgroup/memory/allplay/cgroup.procs 2>/dev/null
    ( cd /tmp && tar xzf "$APT" && sh /tmp/allplay-tesla/restart_media.sh ) 2>&1 | tail -5
    log "  AllPlay 进程：$(pgrep -f allplay-rootd >/dev/null 2>&1 && echo 运行中 || echo 未运行)"
  else
    log "  !! 缺少 allplay 部署包 ($APT)"
  fi
  touch "$S/05_allplay.done"
fi

# ---------- 06 Grok ----------
grok_try

# ---------- 07 图标/自启同步 ----------
if [ ! -f "$S/07_persist.done" ]; then
  log ">>> [07] 图标同步 + 商店自启"
  bash "$CTL" boot-enable 2>&1 | tail -2
  sh "$MARK" icons 2>&1 | tail -5
  touch "$S/07_persist.done"
fi

touch "$S/installed.done"
log ">>> 安装步骤全部完成，执行恢复总流程（autorestore）"
sh /home/tesla/autorestore.sh 9>&-
log "--- 功能状态 ---"
sh "$MARK" feature status 2>&1
[ -f /home/tesla/eap-30012.sh ] && sh /home/tesla/eap-30012.sh status 2>&1
sh /home/tesla/mark-models.sh status 2>&1 | head -6
log "===== 全部完成 $(date) ====="
