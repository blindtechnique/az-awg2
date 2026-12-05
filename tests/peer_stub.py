# Record the last successful set and report it through the real CLI's readback.
PEER = r'''case "$1:$3" in
 set:peer) echo "$4 $8" >".peer-$2"; exit 0 ;;
 show:allowed-ips) cat ".peer-$2"; exit $? ;;
 genkey:*) echo "key-$$"; exit 0 ;;
 pubkey:*) sed 's/^/pub-/'; exit 0 ;;
esac
'''
