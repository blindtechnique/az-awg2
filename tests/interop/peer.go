// SPDX-License-Identifier: GPL-3.0-or-later
// Build this file from each upstream checkout, then run test_interop.py.
// Real loopback UDP, in-memory TUN. No root, routes or system interfaces.
package main

import (
	"bufio"
	"crypto/ecdh"
	"crypto/rand"
	"encoding/binary"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"log"
	"net"
	"os"
	"strings"
	"time"

	"github.com/amnezia-vpn/amneziawg-go/v3/conn"
	"github.com/amnezia-vpn/amneziawg-go/v3/device"
	"github.com/amnezia-vpn/amneziawg-go/v3/tun/tuntest"
)

func must(err error) {
	if err != nil {
		panic(err)
	}
}

func main() {
	t := tuntest.NewChannelTUN()
	logger := device.NewLogger(device.LogLevelSilent, "")
	logger.Errorf = log.Printf
	if os.Getenv("DEBUG_PEER") != "" {
		logger.Verbosef = log.Printf
	}
	d := device.NewDevice(t.TUN(), conn.NewDefaultBind(), logger)
	defer d.Close()
	if len(os.Args) == 2 {
		listener, err := net.Listen("unix", os.Args[1])
		must(err)
		defer listener.Close()
		go func() {
			for {
				c, err := listener.Accept()
				if err != nil {
					return
				}
				go d.IpcHandle(c)
			}
		}()
	}
	key, err := ecdh.X25519().GenerateKey(rand.Reader)
	must(err)
	must(d.IpcSet("private_key=" + hex.EncodeToString(key.Bytes()) + "\nlisten_port=0\n"))
	must(d.Up())
	state, err := d.IpcGet()
	must(err)
	port := strings.Split(strings.Split(state, "listen_port=")[1], "\n")[0]
	fmt.Println(hex.EncodeToString(key.PublicKey().Bytes()), port)
	in := bufio.NewScanner(os.Stdin)
	for in.Scan() {
		var c struct {
			Op, Config     string
			Src, Dst, Size int
		}
		must(json.Unmarshal(in.Bytes(), &c))
		switch c.Op {
		case "set":
			must(d.IpcSet(c.Config))
			fmt.Println("ok")
		case "flags":
			state, err = d.IpcGet()
			must(err)
			for _, line := range strings.Split(state, "\n") {
				if strings.HasPrefix(line, "random_trailers=") || strings.HasPrefix(line, "disable_cookies=") {
					fmt.Print(line, " ")
				}
			}
			fmt.Println()
		case "send":
			p := make([]byte, c.Size)
			p[0] = 0x45
			p[8] = 64
			p[9] = 17
			p[12] = 10
			p[15] = byte(c.Src)
			p[16] = 10
			p[19] = byte(c.Dst)
			binary.BigEndian.PutUint16(p[2:4], uint16(len(p)))
			for i := 20; i < len(p); i++ {
				p[i] = byte(i + c.Src)
			}
			select {
			case t.Outbound <- p:
				fmt.Println("ok")
			case <-time.After(5 * time.Second):
				panic("send timeout")
			}
		case "recv":
			select {
			case p := <-t.Inbound:
				for i := 20; i < len(p); i++ {
					if p[i] != byte(i+int(p[15])) {
						panic("payload mismatch")
					}
				}
				fmt.Println(p[15], p[19], len(p))
			case <-time.After(2 * time.Second):
				fmt.Println("timeout")
			}
		default:
			panic("unknown command")
		}
	}
	must(in.Err())
}
