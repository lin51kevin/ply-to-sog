package main

import (
	"errors"
	"fmt"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"runtime"
)

func main() {
	self, err := os.Executable()
	if err != nil {
		fail(err)
	}
	root := filepath.Dir(self)
	nodeName := "node"
	if runtime.GOOS == "windows" {
		nodeName = "node.exe"
	}
	node := filepath.Join(root, "runtime", nodeName)
	script := filepath.Join(root, "app", "ply-to-sog.mjs")
	for _, p := range []string{node, script} {
		if _, err := os.Stat(p); err != nil {
			fail(fmt.Errorf("incomplete install, missing %s", p))
		}
	}

	cmd := exec.Command(node, append([]string{script}, os.Args[1:]...)...)
	cmd.Stdin, cmd.Stdout, cmd.Stderr = os.Stdin, os.Stdout, os.Stderr
	cmd.Env = append(os.Environ(), "PLY_TO_SOG_BUNDLED=1")

	// The child shares the console and gets Ctrl+C itself; stay alive to relay its exit code.
	signal.Ignore(os.Interrupt)

	if err := cmd.Run(); err != nil {
		var exit *exec.ExitError
		if errors.As(err, &exit) {
			os.Exit(exit.ExitCode())
		}
		fail(err)
	}
}

func fail(err error) {
	fmt.Fprintln(os.Stderr, "ply-to-sog:", err)
	os.Exit(2)
}
