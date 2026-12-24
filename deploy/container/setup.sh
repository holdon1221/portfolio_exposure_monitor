#!/bin/sh
set -eu
umask 077
COLLECTOR=20001 API=20002 EGRESS=20003
FILES="config.toml secrets.toml products.toml backup.key opendart_api_key data_go_kr_api_key collector.env api.toml api-secrets.toml egress.env"
chown $COLLECTOR:$COLLECTOR /data /export && chmod 0700 /data
chown $COLLECTOR:$API /replica && chmod 2750 /replica
uploads=""
for f in $FILES restore.enc; do
  [ ! -e "/import/$f" ] || uploads="$uploads $f"
done
if [ ! -e /config/config.toml ] && [ ! -e /import/config.toml ]; then
  echo "setup: config.toml is missing in the import folder" >&2
  exit 1
fi
if [ -z "$uploads" ]; then
  echo "setup: already configured"
  exit 0
fi
if [ -e /import/restore.enc ] && [ -e /data/monitor.db ]; then
  echo "setup: a database already exists; take restore.enc out of the import folder" >&2
  exit 1
fi
put() {
  [ -e "/import/$1" ] || return 0
  install -o "$3" -g "$3" -m 0400 "/import/$1" "$2/.$1.new"
  mv "$2/.$1.new" "$2/$1"
}
for f in $FILES; do
  case $f in
    api*) put "$f" /api-config $API ;;
    egress.env) put "$f" /egress-config $EGRESS ;;
    *) put "$f" /config $COLLECTOR ;;
  esac
done
if [ -e /import/restore.enc ]; then
  install -o $COLLECTOR -g $COLLECTOR -m 0600 /import/restore.enc /data/restore.enc
  setpriv --reuid $COLLECTOR --regid $COLLECTOR --clear-groups --inh-caps=-all --bounding-set=-all \
    pem-backup restore --config /config/config.toml --file /data/restore.enc --target /data/monitor.db
  unlink /data/restore.enc
  unlink /import/restore.enc
fi
for f in $FILES; do
  [ ! -e "/import/$f" ] || unlink "/import/$f"
done
echo "setup: imported and removed$uploads"
