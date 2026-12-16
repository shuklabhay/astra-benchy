#!/bin/bash
set -euo pipefail

cd "$(dirname "$0")/.."

ask() {
  osascript - "$1" "$2" "$3" <<'APPLESCRIPT'
on run argv
  set promptText to item 1 of argv
  set defaultText to item 2 of argv
  set hideIt to item 3 of argv
  if hideIt is "hidden" then
    set r to display dialog promptText default answer defaultText with title "Bambu A1 mini setup" buttons {"Cancel", "OK"} default button "OK" with hidden answer
  else
    set r to display dialog promptText default answer defaultText with title "Bambu A1 mini setup" buttons {"Cancel", "OK"} default button "OK"
  end if
  return text returned of r
end run
APPLESCRIPT
}

current() {
  [ -f .env ] && grep -E "^$1=" .env | head -1 | cut -d= -f2- || true
}

ip=$(ask "Printer IP address (Settings > WLAN on the printer):" "$(current BAMBU_PRINTER_IP)" "shown")
serial=$(ask "Printer serial number:" "$(current BAMBU_SERIAL)" "shown")
code=$(ask "LAN access code (8 characters):" "" "hidden")

camera=$(current BAMBU_CAMERA_NAME)

umask 077
{
  printf 'BAMBU_PRINTER_IP=%s\n' "$ip"
  printf 'BAMBU_SERIAL=%s\n' "$serial"
  printf 'BAMBU_ACCESS_CODE=%s\n' "$code"
  printf 'BAMBU_CAMERA_NAME=%s\n' "$camera"
} > .env
chmod 600 .env

osascript -e 'display notification "Saved to .env" with title "Bambu A1 mini setup"'
echo "Saved .env"
