#!/bin/sh
# The C compiler, linking statically: eggc runs $CC as one program, so
# the flag goes here. For a VMM the jailer runs, as its jail holds no
# shared libraries:
#
#     CC=tools/cc-static.sh eggc build --release src/main.egg -o build/firecracker
exec cc -static "$@"
