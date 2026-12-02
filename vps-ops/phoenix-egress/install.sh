#!/bin/bash
# Run on the matching host as root from a private copy of this directory.
set -euo pipefail
cd "$(dirname "$0")"
role=${1:?expected a1 or rak}
shift
case "$role" in
a1) iface=enp0s6; address=10.84.10.8; host=origin.example.invalid ;;
rak) iface=ens7; address=198.51.100.20; host=gateway.example.invalid ;;
*) exit 2 ;;
esac
[[ "$(id -u)" == 0 && "$(hostname -s)" == "$host" ]]
ip -4 -o addr show dev "$iface" | grep -Fq " $address/"
D=/etc/cloudops-egress
cmd=${1:?expected key, stage, verify, enable or rollback}
shift
authorize_peer() {
 local pub=${1:?A1 public key file required} alg key rest tmp
 read -r alg key rest < "$pub"
 [[ "$alg" == ssh-ed25519 && "$key" =~ ^[A-Za-z0-9+/=]+$ ]]
 ssh-keygen -lf "$pub" >/dev/null
 local dir=/var/lib/cloudops-egress/.ssh
 install -d -o root -g root -m 755 "$dir"
 tmp=$(mktemp "$dir/.authorized.XXXXXXXX")
 printf 'from="192.0.2.10",restrict,command="/usr/local/lib/cloudops-egress/stream.py" %s %s a1-fixed-egress\n' "$alg" "$key" > "$tmp"
 chmod 644 "$tmp"
 if [[ -e "$dir/authorized_keys" ]] && ! cmp -s "$tmp" "$dir/authorized_keys"; then
   if [[ "$cmd" != authorize ]]; then rm -f "$tmp"; echo 'Key differs; use rak authorize for planned rotation' >&2; return 1; fi
   if [[ $(wc -l < "$dir/authorized_keys") != 1 ]] || ! grep -Eq '^from="[0-9.]+",restrict,command="/usr/local/lib/cloudops-egress/stream.py" ssh-ed25519 [A-Za-z0-9+/=]+ a1-fixed-egress$' "$dir/authorized_keys"; then
     rm -f "$tmp"; echo 'Existing authorization is not the managed single key' >&2; return 1
   fi
   cp -p "$dir/authorized_keys" "$D/prior-authorized-keys"
 fi
 mv -T "$tmp" "$dir/authorized_keys"
}
case "$cmd" in
authorize)
 [[ "$role" == rak && -f "$D/gateway" ]]
 cmp "$D/gateway" rak/etc/cloudops-egress/gateway
 authorize_peer "$1" ;;
key)
 [[ "$role" == a1 ]]
 install -d -m 700 "$D"
 if [[ ! -f "$D/tunnel_ed25519" ]]; then
   ssh-keygen -q -t ed25519 -N '' -C a1-fixed-egress -f "$D/tunnel_ed25519"
 fi
 ssh-keygen -y -f "$D/tunnel_ed25519" ;;
stage)
 # Validate installed files before creating accounts or replacing any state.
 while IFS= read -r -d '' f; do
   dest=/${f#"$role"/}
   [[ ! -e "$dest" ]] || cmp "$f" "$dest"
 done < <(find "$role" -type f -print0)
 install -d -m 700 "$D"
 case "$role" in
 a1)
   [[ -s "$D/tunnel_ed25519" && -f "${1:?trusted RAK known_hosts required}" ]]
   ssh-keygen -F '[198.51.100.20]:44645' -f "$1" >/dev/null
   if [[ -e "$D/known_hosts" ]]; then cmp "$1" "$D/known_hosts"; fi
   if ! getent passwd cloudops-live >/dev/null; then
     useradd --system --user-group --no-create-home --home-dir /var/lib/cloudops-live --shell /usr/sbin/nologin cloudops-live
   fi
   install -m 600 "$1" "$D/known_hosts" ;;
 rak)
   pub=${1:?A1 public key file required}
   read -r alg key rest < "$pub"
   [[ "$alg" == ssh-ed25519 && "$key" =~ ^[A-Za-z0-9+/=]+$ ]]
   ssh-keygen -lf "$pub" >/dev/null
   [[ "$(sysctl -n net.ipv4.ip_forward)" == 0 || -f "$D/gateway" ]]
   if getent passwd cloudops-egress >/dev/null; then
     [[ -f "$D/staging-rak" || -f "$D/gateway" ]]
     [[ "$(getent passwd cloudops-egress | cut -d: -f6-7)" == /var/lib/cloudops-egress:/bin/sh ]]
   else
     touch "$D/staging-rak"
     useradd --system --user-group --no-create-home --home-dir /var/lib/cloudops-egress --shell /bin/sh cloudops-egress
   fi
   authorize_peer "$pub" ;;
 esac
 install -d -m 700 "$D"
 while IFS= read -r -d '' f; do
   dest=/${f#"$role"/}
   # DNS is switched only after the staged tunnel has been checked.
   [[ "$dest" == */resolved.conf.d/* ]] && continue
   mode=644
   case "$dest" in "$D"/*.nft) mode=600 ;; "$D"/*) mode=700 ;; */stream.py) mode=755 ;; esac
   install -D -m "$mode" "$f" "$dest"
 done < <(find "$role" -type f -print0)
 systemctl daemon-reload
 if [[ "$role" == rak ]]; then
   sshd -t
   systemctl reload ssh
   systemctl start cloudops-egress-gateway
 else
   systemctl start cloudops-egress-tunnel
 fi ;;
verify)
 if [[ "$role" == rak ]]; then systemctl is-active cloudops-egress-gateway; fi
 curl -4fsS --max-time 10 https://www.cloudflare.com/cdn-cgi/trace | grep -Fx ip=198.51.100.20 ;;
enable)
 if [[ "$role" == rak ]]; then systemctl enable --now cloudops-egress-gateway; exit; fi
 systemctl start cloudops-egress-tunnel
 # Only the dedicated source uses the candidate table during staging.
 ! ip -4 rule show | grep -Eq '^(6000|610[1-5]):' || exit 1
 ip rule add pref 6000 from 10.84.11.2/32 lookup 210
 trap 'ip rule del pref 6000 from 10.84.11.2/32 lookup 210' EXIT
 curl -4fsS --interface 10.84.11.2 --max-time 10 https://www.cloudflare.com/cdn-cgi/trace | grep -Fx ip=198.51.100.20
 ip rule del pref 6000 from 10.84.11.2/32 lookup 210
 trap - EXIT
 timer=cloudops-egress-rebuild-rollback
 if systemctl is-active --quiet "$timer.timer"; then echo 'Earlier cutover still awaiting confirmation' >&2; exit 1; fi
 systemd-run --quiet --collect --unit="$timer" --on-active=5min "$D/rollback"
 trap '"$D/rollback"' ERR
 systemctl start cloudops-egress-guard cloudops-egress-policy
 install -D -m 644 a1/etc/systemd/resolved.conf.d/81-cloudops-egress.conf /etc/systemd/resolved.conf.d/81-cloudops-egress.conf
 systemctl restart systemd-resolved
 bash ./install.sh a1 verify
 curl -fsS -o /dev/null --max-time 4 -H 'Authorization: Bearer Oracle' http://169.254.169.254/opc/v2/instance/
 echo "Check independent SSH/HTTPS access before committing. To keep the change:"
 echo "systemctl enable cloudops-egress-{guard,policy,tunnel} && systemctl stop $timer.timer" ;;
rollback)
 if [[ "$role" == a1 ]]; then "$D/rollback"; else systemctl disable --now cloudops-egress-gateway; fi ;;
*) exit 2 ;;
esac
