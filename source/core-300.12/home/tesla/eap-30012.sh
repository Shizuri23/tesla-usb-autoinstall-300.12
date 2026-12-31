#!/bin/sh
# eap-30012.sh — Tesla AMD INFOZ 2026.26.300.12 专用补丁（整合版）
#   - EAP（libUtils 2 处 + 1000m 召唤 libGUI 2 处 + 保活）
#   - 自动换挡（libGUI 2 处 + libVAPI 2 处）
#   - AP 速度限制（libVAPI 2 处）
#   - TLSSC 红绿灯/停车标志控制（libGUI 5 处 + libVAPI 5 处）
# 复用 /var/car-menu/libUtils.patch、libGUI.patch、libVAPI.patch，与 autorestore.sh 统一挂载管理。
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export PATH

INCLUDE_EAP_30012=1
INCLUDE_AUTOSHIFT_30012=1
INCLUDE_APSPEED_30012=1
INCLUDE_TLSSC_30012=1
[ -f /home/tesla/u/config ] && . /home/tesla/u/config

L=/home/tesla/eap
LIB=/usr/tesla/UI/lib/libQtCarUtils.so.1.0.0
COPY=/var/car-menu/libUtils.patch
UTILS_ORIG_SHA=0f23fb29509982e93ddf5154e62deef08fbb36fe612ca1d5972e29c869e6d849

GB=/usr/tesla/UI/lib/libQtCarGUI.so.1.0.0
GC=/var/car-menu/libGUI.patch
GUI_ORIG_1=c5f857c06685c90f85b2010000c5fa114318
GUI_ORIG_2=c5f857c06685c90f8582010000c5fa11431c
GUI_PATCH_1=c7431800007a449090909090909090909090

VB=/usr/tesla/UI/lib/libQtCarVAPI.so.1.0.0
VC=/var/car-menu/libVAPI.patch

AS_GUI_1=63850464
AS_GUI_2=63850512
AS_VAPI_1=7560416
AS_VAPI_2=7560464
AS_ORIG_1=4883ec08
AS_ORIG_2=55534883
AS_PATCH=b001c390

# AP 速度限制（VAPI 2 处）
APSPD_1=7901637
APSPD_2=7933774

# TLSSC（GUI 5 处 + VAPI 5 处）
TL_GUI_MAPS=63855664
TL_GUI_LOC=63957536
TL_GUI_CTRL=63987968
TL_GUI_CIPV=63988144
TL_GUI_ALLOW=63988320

TL_VAPI_MAPS=7565616
TL_VAPI_LOC=7667488
TL_VAPI_CTRL=7697920
TL_VAPI_CIPV=7698096
TL_VAPI_ALLOW=7698272

odhex() { od -An -tx1 -j "$2" -N "$3" "$1" 2>/dev/null | tr -d ' \n'; }
sha() { sha256sum "$1" 2>/dev/null | awk '{print $1}'; }
mounted() { awk -v t="$1" '$2==t{f=1} END{exit !f}' /proc/mounts 2>/dev/null; }
is_30012() {
  case "$(cat /etc/customer-version 2>/dev/null)" in
    *300.12*) return 0 ;;
    *) return 1 ;;
  esac
}

stop_ui_once() {
  if [ "${_UI_STOPPED:-0}" = 0 ]; then
    /sbin/sv stop qtcar 2>/dev/null || true
    /sbin/sv stop qtcar-vehicle 2>/dev/null || true
    sleep 1
    _UI_STOPPED=1
  fi
}

# patch_site <file> <off> <len> <orig_hex> <new_hex> <octal_printf>
patch_site() {
  f=$1; off=$2; n=$3; orig=$4; newh=$5; oct=$6
  cur=$(odhex "$f" "$off" "$n")
  if [ "$cur" = "$newh" ]; then return 0; fi
  if [ "$cur" != "$orig" ]; then return 2; fi
  printf "$oct" | dd of="$f" bs=1 seek="$off" conv=notrunc 2>/dev/null
  [ "$(odhex "$f" "$off" "$n")" = "$newh" ]
}

site_needs() {
  cur=$(odhex "$1" "$2" "$3")
  [ "$cur" = "$4" ]
}

cmd_prepare() {
  is_30012 || { echo "eap-30012: skip (not 300.12)"; return 0; }
  mkdir -p /var/car-menu "$L" 2>/dev/null || true
  _UI_STOPPED=0

  # 1) libQtCarUtils.so.1.0.0 -> /var/car-menu/libUtils.patch (EAP)
  if [ "$INCLUDE_EAP_30012" = 1 ]; then
    [ -f "$COPY" ] || { cp -a "$LIB" "$COPY" 2>/dev/null && chmod 644 "$COPY" 2>/dev/null; }
    if [ -f "$COPY" ]; then
      if [ "$(odhex "$COPY" 4704928 1)" = "c3" ] && [ "$(odhex "$COPY" 4706215 5)" = "b801000000" ]; then
        echo "eap-30012: libUtils.patch already patched"
      elif [ "$(sha "$COPY")" = "$UTILS_ORIG_SHA" ]; then
        cp -f "$COPY" "$COPY.new" && chmod 644 "$COPY.new"
        printf '\303' | dd of="$COPY.new" bs=1 seek=4704928 conv=notrunc 2>/dev/null
        printf '\270\001\000\000\000' | dd of="$COPY.new" bs=1 seek=4706215 conv=notrunc 2>/dev/null
        if [ "$(odhex "$COPY.new" 4704928 1)" = "c3" ] && [ "$(odhex "$COPY.new" 4706215 5)" = "b801000000" ]; then
          if mounted "$LIB"; then
            stop_ui_once
            umount "$LIB" 2>/dev/null || umount -l "$LIB" 2>/dev/null || true
          fi
          mv -f "$COPY.new" "$COPY" && chmod 644 "$COPY"
          echo "eap-30012: libUtils.patch patched ok"
        else
          rm -f "$COPY.new"
          echo "eap-30012: !! libUtils.patch verify failed"
        fi
      else
        echo "eap-30012: libUtils.patch sha mismatch ($(sha "$COPY")), skip"
      fi
    fi
  fi

  # 2) libQtCarGUI.so.1.0.0 -> /var/car-menu/libGUI.patch (Summon 1000m + Autoshift GUI + TLSSC GUI)
  if [ "$INCLUDE_EAP_30012" = 1 ] || [ "$INCLUDE_AUTOSHIFT_30012" = 1 ] || [ "$INCLUDE_TLSSC_30012" = 1 ]; then
    [ -f "$GC" ] || { cp -a "$GB" "$GC" 2>/dev/null && chmod 644 "$GC" 2>/dev/null; }
    if [ -f "$GC" ]; then
      need_summon=0
      if [ "$INCLUDE_EAP_30012" = 1 ]; then
        if [ "$(odhex "$GC" 47448929 18)" = "$GUI_PATCH_1" ]; then
          echo "eap-30012: libGUI.patch 1000m already patched"
        elif [ "$(odhex "$GC" 47448929 18)" = "$GUI_ORIG_1" ] && [ "$(odhex "$GC" 47448961 18)" = "$GUI_ORIG_2" ]; then
          need_summon=1
        fi
      fi

      need_as_gui=0
      if [ "$INCLUDE_AUTOSHIFT_30012" = 1 ]; then
        if [ "$(odhex "$GC" $AS_GUI_1 4)" = "$AS_PATCH" ] && [ "$(odhex "$GC" $AS_GUI_2 4)" = "$AS_PATCH" ]; then
          echo "eap-30012: libGUI.patch autoshift already patched"
        elif [ "$(odhex "$GC" $AS_GUI_1 4)" = "$AS_ORIG_1" ] && [ "$(odhex "$GC" $AS_GUI_2 4)" = "$AS_ORIG_2" ]; then
          need_as_gui=1
        fi
      fi

      need_tl_gui=0
      if [ "$INCLUDE_TLSSC_30012" = 1 ]; then
        if [ "$(odhex "$GC" $TL_GUI_CTRL 6)" = "b001c3909090" ] && [ "$(odhex "$GC" $TL_GUI_LOC 4)" = "b001c390" ]; then
          echo "eap-30012: libGUI.patch tlssc already patched"
        elif site_needs "$GC" $TL_GUI_MAPS 6 55534883ec28 && site_needs "$GC" $TL_GUI_LOC 4 4883ec08 \
          && site_needs "$GC" $TL_GUI_CTRL 6 55534883ec28 && site_needs "$GC" $TL_GUI_CIPV 8 415455534883ec20 \
          && site_needs "$GC" $TL_GUI_ALLOW 4 4883ec08; then
          need_tl_gui=1
        else
          echo "eap-30012: libGUI.patch tlssc bytes mismatch, skip"
        fi
      fi

      if [ "$need_summon" = 1 ] || [ "$need_as_gui" = 1 ] || [ "$need_tl_gui" = 1 ]; then
        cp -f "$GC" "$GC.new" && chmod 644 "$GC.new"
        ok_gui=1
        if [ "$need_summon" = 1 ]; then
          printf '\307\103\030\000\000\172\104\220\220\220\220\220\220\220\220\220\220\220' | dd of="$GC.new" bs=1 seek=47448929 conv=notrunc 2>/dev/null
          printf '\307\103\034\000\000\172\104\220\220\220\220\220\220\220\220\220\220\220' | dd of="$GC.new" bs=1 seek=47448961 conv=notrunc 2>/dev/null
          [ "$(odhex "$GC.new" 47448929 18)" = "$GUI_PATCH_1" ] || ok_gui=0
        fi
        if [ "$need_as_gui" = 1 ]; then
          patch_site "$GC.new" $AS_GUI_1 4 $AS_ORIG_1 $AS_PATCH '\260\001\303\220' || ok_gui=0
          patch_site "$GC.new" $AS_GUI_2 4 $AS_ORIG_2 $AS_PATCH '\260\001\303\220' || ok_gui=0
        fi
        if [ "$need_tl_gui" = 1 ]; then
          patch_site "$GC.new" $TL_GUI_MAPS  6 55534883ec28     b001c3909090     '\260\001\303\220\220\220' || ok_gui=0
          patch_site "$GC.new" $TL_GUI_LOC   4 4883ec08         b001c390         '\260\001\303\220' || ok_gui=0
          patch_site "$GC.new" $TL_GUI_CTRL  6 55534883ec28     b001c3909090     '\260\001\303\220\220\220' || ok_gui=0
          patch_site "$GC.new" $TL_GUI_CIPV  8 415455534883ec20 b001c39090909090 '\260\001\303\220\220\220\220\220' || ok_gui=0
          patch_site "$GC.new" $TL_GUI_ALLOW 4 4883ec08         b001c390         '\260\001\303\220' || ok_gui=0
        fi
        if [ "$ok_gui" = 1 ]; then
          if mounted "$GB"; then
            stop_ui_once
            umount "$GB" 2>/dev/null || umount -l "$GB" 2>/dev/null || true
          fi
          mv -f "$GC.new" "$GC" && chmod 644 "$GC"
          echo "eap-30012: libGUI.patch patched ok (summon=$need_summon autoshift=$need_as_gui tlssc=$need_tl_gui)"
        else
          rm -f "$GC.new"
          echo "eap-30012: !! libGUI.patch verify failed"
        fi
      fi
    fi
  fi

  # 3) libQtCarVAPI.so.1.0.0 -> /var/car-menu/libVAPI.patch (Autoshift VAPI + AP Speed + TLSSC VAPI)
  if [ "$INCLUDE_AUTOSHIFT_30012" = 1 ] || [ "$INCLUDE_APSPEED_30012" = 1 ] || [ "$INCLUDE_TLSSC_30012" = 1 ]; then
    [ -f "$VC" ] || { cp -a "$VB" "$VC" 2>/dev/null && chmod 644 "$VC" 2>/dev/null; }
    if [ -f "$VC" ]; then
      need_as_vapi=0
      if [ "$INCLUDE_AUTOSHIFT_30012" = 1 ]; then
        if [ "$(odhex "$VC" $AS_VAPI_1 4)" = "$AS_PATCH" ] && [ "$(odhex "$VC" $AS_VAPI_2 4)" = "$AS_PATCH" ]; then
          echo "eap-30012: libVAPI.patch autoshift already patched"
        elif [ "$(odhex "$VC" $AS_VAPI_1 4)" = "$AS_ORIG_1" ] && [ "$(odhex "$VC" $AS_VAPI_2 4)" = "$AS_ORIG_2" ]; then
          need_as_vapi=1
        fi
      fi

      need_apspd=0
      if [ "$INCLUDE_APSPEED_30012" = 1 ]; then
        if [ "$(odhex "$VC" $APSPD_1 3)" = "83c880" ] && [ "$(odhex "$VC" $APSPD_2 3)" = "31c090" ]; then
          echo "eap-30012: libVAPI.patch apspeed already patched"
        elif site_needs "$VC" $APSPD_1 3 83e07f && site_needs "$VC" $APSPD_2 3 83e001; then
          need_apspd=1
        else
          echo "eap-30012: libVAPI.patch apspeed bytes mismatch, skip"
        fi
      fi

      need_tl_vapi=0
      if [ "$INCLUDE_TLSSC_30012" = 1 ]; then
        if [ "$(odhex "$VC" $TL_VAPI_CTRL 6)" = "b001c3909090" ] && [ "$(odhex "$VC" $TL_VAPI_LOC 4)" = "b001c390" ]; then
          echo "eap-30012: libVAPI.patch tlssc already patched"
        elif site_needs "$VC" $TL_VAPI_MAPS 6 55534883ec28 && site_needs "$VC" $TL_VAPI_LOC 4 4883ec08 \
          && site_needs "$VC" $TL_VAPI_CTRL 6 55534883ec28 && site_needs "$VC" $TL_VAPI_CIPV 8 415455534883ec20 \
          && site_needs "$VC" $TL_VAPI_ALLOW 4 4883ec08; then
          need_tl_vapi=1
        else
          echo "eap-30012: libVAPI.patch tlssc bytes mismatch, skip"
        fi
      fi

      if [ "$need_as_vapi" = 1 ] || [ "$need_apspd" = 1 ] || [ "$need_tl_vapi" = 1 ]; then
        cp -f "$VC" "$VC.new" && chmod 644 "$VC.new"
        ok_vapi=1
        if [ "$need_as_vapi" = 1 ]; then
          patch_site "$VC.new" $AS_VAPI_1 4 $AS_ORIG_1 $AS_PATCH '\260\001\303\220' || ok_vapi=0
          patch_site "$VC.new" $AS_VAPI_2 4 $AS_ORIG_2 $AS_PATCH '\260\001\303\220' || ok_vapi=0
        fi
        if [ "$need_apspd" = 1 ]; then
          patch_site "$VC.new" $APSPD_1 3 83e07f 83c880 '\203\310\200' || ok_vapi=0
          patch_site "$VC.new" $APSPD_2 3 83e001 31c090 '\061\300\220' || ok_vapi=0
        fi
        if [ "$need_tl_vapi" = 1 ]; then
          patch_site "$VC.new" $TL_VAPI_MAPS  6 55534883ec28     b001c3909090     '\260\001\303\220\220\220' || ok_vapi=0
          patch_site "$VC.new" $TL_VAPI_LOC   4 4883ec08         b001c390         '\260\001\303\220' || ok_vapi=0
          patch_site "$VC.new" $TL_VAPI_CTRL  6 55534883ec28     b001c3909090     '\260\001\303\220\220\220' || ok_vapi=0
          patch_site "$VC.new" $TL_VAPI_CIPV  8 415455534883ec20 b001c39090909090 '\260\001\303\220\220\220\220\220' || ok_vapi=0
          patch_site "$VC.new" $TL_VAPI_ALLOW 4 4883ec08         b001c390         '\260\001\303\220' || ok_vapi=0
        fi
        if [ "$ok_vapi" = 1 ]; then
          if mounted "$VB"; then
            stop_ui_once
            umount "$VB" 2>/dev/null || umount -l "$VB" 2>/dev/null || true
          fi
          mv -f "$VC.new" "$VC" && chmod 644 "$VC"
          echo "eap-30012: libVAPI.patch patched ok (autoshift=$need_as_vapi apspeed=$need_apspd tlssc=$need_tl_vapi)"
        else
          rm -f "$VC.new"
          echo "eap-30012: !! libVAPI.patch verify failed"
        fi
      fi
    fi
  fi
}

cmd_active() {
  is_30012 || return 1
  if [ "$INCLUDE_EAP_30012" = 1 ] && [ -f "$COPY" ] && [ "$(odhex "$COPY" 4704928 1)" = "c3" ]; then return 0; fi
  if [ "$INCLUDE_AUTOSHIFT_30012" = 1 ] && [ -f "$VC" ] && [ "$(odhex "$VC" $AS_VAPI_1 4)" = "$AS_PATCH" ]; then return 0; fi
  if [ "$INCLUDE_APSPEED_30012" = 1 ] && [ -f "$VC" ] && [ "$(odhex "$VC" $APSPD_1 3)" = "83c880" ]; then return 0; fi
  if [ "$INCLUDE_TLSSC_30012" = 1 ] && [ -f "$VC" ] && [ "$(odhex "$VC" $TL_VAPI_CTRL 6)" = "b001c3909090" ]; then return 0; fi
  return 1
}

cmd_apply() {
  cmd_active || return 0
  mkdir -p "$L" 2>/dev/null || true

  if [ "$INCLUDE_EAP_30012" = 1 ] && [ -f "$COPY" ] && [ "$(odhex "$COPY" 4704928 1)" = "c3" ]; then
    cat > "$L/ka.sh" <<'KA'
#!/bin/sh
PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export PATH
D=/home/tesla/eap
L=$D/eap.log
while true; do
  v=$(ldvs 2>/dev/null | grep '^VAPI_autopilot,' | head -1 | cut -d, -f2)
  if [ "$v" != "Enhanced" ] && [ "$v" != "SelfDriving" ]; then
    sdv VAPI_autopilot 2 >/dev/null 2>&1
    echo "$(date '+%m-%d %H:%M:%S') vapi was $v -> set 2" >> "$L"
  fi
  for kv in \
    "FEATURE_dasLaneSupportSystemEnabled true" \
    "FEATURE_dasDriveOnNavEnabled true" \
    "FEATURE_dasDriveOnNavMapsOkay true" \
    "FEATURE_enableTeslaLanePositionAlgo true" \
    "FEATURE_useWayLaneProb true" \
    "FEATURE_actuallySmartSummonEnabled true" \
    "FEATURE_teslaAutoparkDisabled false"; do
    k=${kv% *}; val=${kv#* }
    cur=$(ldvs 2>/dev/null | grep "^$k," | head -1 | cut -d, -f2)
    [ "$cur" = "$val" ] || sdv "$k" "$val" >/dev/null 2>&1
  done
  s=$(wc -c < "$L" 2>/dev/null || echo 0)
  if [ "$s" -gt 50000 ]; then tail -100 "$L" > "$L.t" && mv "$L.t" "$L"; fi
  sleep 5
done
KA
    chmod 755 "$L/ka.sh"
    P=$(cat "$L/ka.pid" 2>/dev/null)
    [ -n "$P" ] && kill "$P" 2>/dev/null || true
    setsid /bin/sh "$L/ka.sh" </dev/null >/dev/null 2>&1 9>&- &
    echo $! > "$L/ka.pid"

    sdv VAPI_autopilot 2 >/dev/null 2>&1
    for kv in \
      "FEATURE_dasLaneSupportSystemEnabled true" \
      "FEATURE_dasDriveOnNavEnabled true" \
      "FEATURE_dasDriveOnNavMapsOkay true" \
      "FEATURE_enableTeslaLanePositionAlgo true" \
      "FEATURE_useWayLaneProb true" \
      "FEATURE_actuallySmartSummonEnabled true" \
      "FEATURE_teslaAutoparkDisabled false"; do
      sdv $kv >/dev/null 2>&1
    done
  fi

  if [ "$INCLUDE_AUTOSHIFT_30012" = 1 ] && [ -f "$VC" ] && [ "$(odhex "$VC" $AS_VAPI_1 4)" = "$AS_PATCH" ]; then
    sdv GUI_autoshiftDR true >/dev/null 2>&1 || true
    sdv VAPI_smartShiftStatus Enabled >/dev/null 2>&1 || true
  fi
  echo "eap-30012: apply done (ka pid=$(cat "$L/ka.pid" 2>/dev/null), vapi=$(ldvs 2>/dev/null | grep '^VAPI_autopilot,' | head -1 | cut -d, -f2))"
}

cmd_status() {
  v=$(ldvs 2>/dev/null | grep '^VAPI_autopilot,' | head -1 | cut -d, -f2)
  u="no"; [ -f "$COPY" ] && [ "$(odhex "$COPY" 4704928 1)" = "c3" ] && u="patched"
  g="no"; [ -f "$GC" ] && [ "$(odhex "$GC" 47448929 18)" = "$GUI_PATCH_1" ] && g="1000m"
  as="no"; [ -f "$GC" ] && [ -f "$VC" ] && [ "$(odhex "$GC" $AS_GUI_1 4)" = "$AS_PATCH" ] && [ "$(odhex "$VC" $AS_VAPI_1 4)" = "$AS_PATCH" ] && as="patched"
  ap="no"; [ -f "$VC" ] && [ "$(odhex "$VC" $APSPD_1 3)" = "83c880" ] && [ "$(odhex "$VC" $APSPD_2 3)" = "31c090" ] && ap="patched"
  tl="no"; [ -f "$GC" ] && [ -f "$VC" ] && [ "$(odhex "$GC" $TL_GUI_CTRL 6)" = "b001c3909090" ] && [ "$(odhex "$VC" $TL_VAPI_CTRL 6)" = "b001c3909090" ] && tl="patched"
  kp=$(cat "$L/ka.pid" 2>/dev/null)
  ks="stopped"; [ -n "$kp" ] && kill -0 "$kp" 2>/dev/null && ks="running($kp)"
  echo "EAP_30012: vapi=$v utils=$u summon=$g autoshift=$as apspeed=$ap tlssc=$tl keepalive=$ks"
}

case "${1:-}" in
  prepare) cmd_prepare ;;
  active)  cmd_active ;;
  apply)   cmd_apply ;;
  status)  cmd_status ;;
  *) echo "usage: $0 {prepare|active|apply|status}" >&2; exit 1 ;;
esac
