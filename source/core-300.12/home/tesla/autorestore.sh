#!/bin/sh
# [usb-autoinstall] 恢复总入口：补丁 bind 挂载 + 服务重启 + 数据值 + 商店/图标/AllPlay/模型/Grok（幂等）
# 由 U 盘触发（/home/tesla/u/run.sh）调用；车机重启 / 再次插拔 U 盘都会自动恢复全部功能。
LOG=/var/tmp/autorestore.log
[ -d /var/tmp ] || mkdir -p /var/tmp 2>/dev/null || true
[ -d /var/tmp ] || LOG=/tmp/autorestore.log
exec >> "$LOG" 2>&1
echo "=== autorestore $(date) ==="
D=/home/tesla/u
S=$D/state
FEATS=$S/features
# 旧版无 features 清单时按全开处理（兼容已有本车配置）
legacy=0
[ -f "$FEATS" ] || legacy=1
has(){ [ "$legacy" = 1 ] && return 0; grep -qw "$1" "$FEATS" 2>/dev/null; }
grok_on(){
  [ -f "$S/grok.on" ] && return 0
  [ "$legacy" = 1 ] && [ -f /var/etc/features/grok ] && return 0
  return 1
}
setall(){ dbus-send --system --print-reply --dest=com.tesla.CenterDisplayDbus /LocalDataValue com.tesla.LocalDataValue.DataSetValueRequest string:"$1" variant:boolean:"$2" >/dev/null 2>&1; /usr/local/bin/sdv "$1" "$2" >/dev/null 2>&1; }
sdv(){ /usr/local/bin/sdv "$@" >/dev/null 2>&1 || true; }

[ -e /sys/kernel/security/xpin/enforce ] && echo 0 > /sys/kernel/security/xpin/enforce

# 核心脚本 / grok 文件丢了就从 /home 里的离线负载补回来
if [ -f "$D/core.tar.gz" ] && [ ! -f /home/tesla/mark-apps.sh ]; then tar -xzf "$D/core.tar.gz" -C /; fi
if [ -f "$D/grok-gw.tar.gz" ] && [ ! -d /var/etc/grok-gw ]; then mkdir -p /var/etc && tar -xzf "$D/grok-gw.tar.gz" -C /var/etc; fi

# 0.5) 2026.26.300.12 专用 EAP + 1000m 召唤补丁（校验匹配时直接打进 /var/car-menu/libUtils.patch & libGUI.patch）
[ -f /home/tesla/eap-30012.sh ] && sh /home/tesla/eap-30012.sh prepare

# 1) 补丁副本 bind 挂载（副本与目标都存在才挂）
bindf(){
  [ -f "$1" ] && [ -f "$2" ] || { echo "skip bind (missing) $1 -> $2"; return 0; }
  grep -q " $2 " /proc/mounts || { umount -l "$2" 2>/dev/null; mount --bind "$1" "$2" 2>/dev/null || echo "bind fail $1 -> $2"; }
  # /var 带 noexec，bind 后必须 remount,exec，否则 QtCar 起不来只剩 T 标
  mount -o remount,bind,exec,nosuid,nodev "$2" 2>/dev/null || mount -o remount,exec "$2" 2>/dev/null || true
}
bindf /var/car-menu/QtCarServer.patch /usr/tesla/UI/bin/QtCarServer
bindf /var/car-menu/libGUI.patch /usr/tesla/UI/lib/libQtCarGUI.so.1.0.0
bindf /var/car-menu/libVAPI.patch /usr/tesla/UI/lib/libQtCarVAPI.so.1.0.0
bindf /var/car-menu/libUtils.patch /usr/tesla/UI/lib/libQtCarUtils.so.1.0.0

# 2) 实时摄像头：去工厂门控 + 远程录像标志
if has livecam-car; then
  HL=/var/car-menu/mark-apps-bundle/livecam/hl_run.patched
  [ -f "$HL" ] || HL=/var/tmp/infoz_livecam_patch/hl_run.patched
  [ -f "$HL" ] && bindf "$HL" /etc/sv/hermes-livestream/run
  mkdir -p /tmp/dashcam
  printf '\n' > /tmp/dashcam/remote_dashcam_enabled
  chown tesla:tesla /tmp/dashcam/remote_dashcam_enabled 2>/dev/null || true
  chmod 770 /tmp/dashcam/remote_dashcam_enabled 2>/dev/null || true
fi

# 3) 重启相关服务（让补丁与数据值生效）
/sbin/sv up hermes-livestream 2>/dev/null || true
if [ -f /home/tesla/eap-30012.sh ] && sh /home/tesla/eap-30012.sh active; then
  # 300.12 EAP 需要先起 qtcar-vehicle、写 VAPI_autopilot=2 + 启动保活，再起 qtcar
  /sbin/sv stop qtcar 2>/dev/null || true
  /sbin/sv stop qtcar-vehicle 2>/dev/null || true
  sleep 1
  /sbin/sv restart qtcar-carserver 2>/dev/null || true
  /sbin/sv start qtcar-vehicle 2>/dev/null || true
  sleep 3
  sh /home/tesla/eap-30012.sh apply
  /sbin/sv start qtcar 2>/dev/null || true
  sleep 15
else
  /sbin/sv restart qtcar-carserver 2>/dev/null || true
  /sbin/sv restart qtcar 2>/dev/null || true
  /sbin/sv restart qtcar-vehicle 2>/dev/null || true
  sleep 20
fi

# 4) 数据值（仅对已启用的功能写入，避免固件不匹配时误开）
i=0
while [ "$i" -lt 5 ]; do
  if has livecam-car; then
    for k in FEATURE_CamViewerServiceEnabled GUI_CamViewerServiceEnabled GUI_mobileCameraAccessEnabled GUI_mobileAccessEnabled FEATURE_webcamEnabled; do setall "$k" true; done
  fi
  if has autoshift; then sdv GUI_autoshiftDR true; sdv VAPI_smartShiftStatus Enabled; fi
  if has sentry; then
    setall GUI_sentryModeDefaultRequest true
    setall GUI_sentryModeCameraDetection true
    setall GUI_sentryModeUserAgreement true
  fi
  if has highbeam; then sdv GUI_autoHiLoBeamOnRequest true; fi
  i=$((i + 1))
  sleep 2
done

# 5) PlaidBox 应用商店
bash /opt/games/usr/appstore/bin/appstore-ctl.sh enable 2>&1 | tail -1
echo THAWED > /sys/fs/cgroup/freezer/chromium/freezer.state 2>/dev/null

# 6) 侧载图标（WiFi 热点 / 车辆模型管理器）
if [ -d /var/car-menu/sideload-icons ]; then
  _WEB=/usr/tesla/UI/assets/web-apps
  _added=0
  for _d in /var/car-menu/sideload-icons/*/; do
    [ -d "$_d" ] || continue
    _b=$(basename "$_d")
    [ -d "$_WEB/$_b" ] && continue
    cp -a "$_d" "$_WEB/$_b" 2>/dev/null && chmod -R a+rX "$_WEB/$_b" 2>/dev/null && _added=1
  done
  if [ "$_added" = 1 ]; then
    echo "侧载图标已补回，重启桌面刷新"
    /sbin/sv restart qtcar >/dev/null 2>&1 || true
  fi
fi

# 7) AllPlay 无线 CarPlay（/tmp 重启即失，从持久包重新展开；300.12 用专用构建）
APT=/var/car-menu/allplay-tesla-deploy.tar.gz
case "$(cat /etc/customer-version 2>/dev/null)" in
  *300.12*) [ -f /var/car-menu/allplay-tesla-deploy-300.12.tar.gz ] && APT=/var/car-menu/allplay-tesla-deploy-300.12.tar.gz ;;
esac
if [ -f "$APT" ]; then
  /sbin/sv start bluetoothd >/dev/null 2>&1 || true
  mkdir -p /sys/fs/cgroup/memory/allplay
  echo 2147483648 > /sys/fs/cgroup/memory/allplay/memory.memsw.limit_in_bytes 2>/dev/null
  echo 2147483648 > /sys/fs/cgroup/memory/allplay/memory.limit_in_bytes 2>/dev/null
  echo $$ > /sys/fs/cgroup/memory/allplay/cgroup.procs 2>/dev/null
  cd /tmp && tar xzf "$APT" && sh /tmp/allplay-tesla/restart_media.sh 2>&1 | tail -3
  # 等待 allplay-rootd.sock 就绪后自动开启热点与 SIM 流量共享
  if [ -x /tmp/allplay-tesla/bin/allplay-rootd ]; then
    _w=0; while [ ! -S /run/allplay-rootd.sock ] && [ "$_w" -lt 15 ]; do sleep 1; _w=$((_w+1)); done
    if [ -S /run/allplay-rootd.sock ]; then
      /tmp/allplay-tesla/bin/allplay-rootd --request hotspot on 2>&1 | tail -2 || true
      /tmp/allplay-tesla/bin/allplay-rootd --request sim-share on 2>&1 | tail -2 || true
    fi
  fi
fi

INCLUDE_MODELS=1; INCLUDE_SR=0
[ -f "$D/config" ] && . "$D/config"
# 8) 车辆模型管理器（仅 INCLUDE_MODELS=1 且非 SR 模式时启用）
if [ "$INCLUDE_MODELS" = 1 ] && [ -f /home/thirdparty/apviz-models/scripts/start.sh ]; then
  if [ -f /var/car-menu/feature-state/lanesmooth.on ] && [ ! -f /var/car-menu/feature-state/lanesmooth.off ]; then
    sh /home/thirdparty/apviz-models/scripts/stop.sh >/dev/null 2>&1 || true
  else
    [ -x /home/tesla/apviz-bin-patch.sh ] && sh /home/tesla/apviz-bin-patch.sh
    [ -x /home/tesla/apviz-catalog-fix.sh ] && sh /home/tesla/apviz-catalog-fix.sh
    pidof apviz-modelsd >/dev/null 2>&1 || sh /home/thirdparty/apviz-models/scripts/start.sh
  fi
fi

# 9) SR 显示增强（仅 INCLUDE_SR=1 且两层挂载丢失时恢复，避免无谓重启 UI）
if [ "$INCLUDE_SR" = 1 ] && [ -f /var/car-menu/feature-state/lanesmooth.on ] && [ ! -f /var/car-menu/feature-state/lanesmooth.off ] && [ -f /home/tesla/mark-apps.sh ]; then
  if ! grep -q " /usr/tesla/UI/lib/libApVizGodot.so.1.0.0 " /proc/mounts || ! grep -q " /usr/tesla/UI/assets/ap_visualization.zip " /proc/mounts; then
    sh /home/tesla/mark-apps.sh apviz on 2>&1 | tail -5
  fi
fi

# 10) 保活服务 + 模型相关修正 + 换档锁定自定义车模（仅 INCLUDE_MODELS=1 时启用，否则保持原厂虚幻引擎 unreal-apviz）
if [ "$INCLUDE_MODELS" = 1 ]; then
  if [ -f /home/tesla/apviz-keepalive.sh ]; then
    mkdir -p /service/apviz-keepalive
    printf '#!/bin/sh\nexec /bin/sh /home/tesla/apviz-keepalive.sh\n' > /service/apviz-keepalive/run
    chmod +x /service/apviz-keepalive/run
    /sbin/sv start apviz-keepalive >/dev/null 2>&1 || true
  fi
  [ -f /home/tesla/apviz-parkfree.sh ] && sh /home/tesla/apviz-parkfree.sh
  [ -f /home/tesla/apviz-lock-model.sh ] && sh /home/tesla/apviz-lock-model.sh
  /sbin/sv stop unreal-apviz >/dev/null 2>&1 || true
  /sbin/sv start apviz >/dev/null 2>&1 || true
fi
echo "autorestore done"

# 11) Grok 原生助手换后端（仅当已启用）
if grok_on && [ -f /var/etc/grok-gw/sandbox-car-assist.vars ]; then
  # 用拷贝覆盖，不要 bind 挂载（bind 后 PlaidBox 同步 sandbox-vars 会 EBUSY 中止 → 商店/网页应用全挂）
  grep -q " /etc/sandbox.d/vars/car-assist.vars " /proc/mounts 2>/dev/null && umount -l /etc/sandbox.d/vars/car-assist.vars 2>/dev/null
  [ -d /etc/sandbox.d/vars ] && cp -f /var/etc/grok-gw/sandbox-car-assist.vars /etc/sandbox.d/vars/car-assist.vars 2>/dev/null && chmod 644 /etc/sandbox.d/vars/car-assist.vars 2>/dev/null
  [ -f /var/etc/features/grok ] || touch /var/etc/features/grok
  for k in FEATURE_enableGrokEarlyAccess FEATURE_enableGrokForcedOverride GUI_featureGrokEnabled; do sdv "$k" true; done
  /sbin/sv restart car-assist 2>/dev/null || true
  if [ -f /home/tesla/grok-persist.sh ]; then
    setsid /bin/sh /home/tesla/grok-persist.sh >/dev/null 2>&1 </dev/null &
  fi
fi
