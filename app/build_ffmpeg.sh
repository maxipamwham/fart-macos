#!/bin/bash
# Run in a fresh workspace with tools, arm64/sdk and intel/sdk already provisioned.
set -euo pipefail
w=$PWD
a=${1:?Choose prepare, arm64 or intel}
if [[ $a = prepare ]]; then
    recipe=ffmpeg-9.1.0-lgpl_hcf4c8a6_2.conda
    echo "a7a5c7219a9232e2017f7584922b50e96c1d6d7b55737184f94e394a229d13c7  ffmpeg-9.1.tar.gz" | shasum -a 256 -c -
    if [[ ! -d recipe ]]; then
        echo "98a5321914147872e267a1b1d9f86c898e3f3ef84cffabca23425f3d5a414da1  $recipe" | shasum -a 256 -c -
        micromamba package extract "$recipe" recipe
    fi
    shasum -a 256 -c - <<'PATCHES'
9e4eeb1e0a7310d0206a9f1f952ab84b034895e047ba96e1f7a046ff596da64f  recipe/info/recipe/patches/0002-Revert-compat-Use-instead-of-for-rc.exe-options.patch
a6e22a65ff18a049c387245a205ba2c60897ae64c5d77d588af1f98a87f326d9  recipe/info/recipe/patches/0003-disable-gnu-windres.patch
9db6393daef77595f5841f210700b64fada1fb0922818ebeea5f1e38201790e2  recipe/info/recipe/patches/0004-Remove-private-requirements-to-help-downstream-compi.patch
cfd87d990b2ee9a45a68f3c406d1f7c2bcc00f7288b4aa6cdcc7d34f71b1841f  recipe/info/recipe/patches/0005-Chromium-patches-for-qtwebengine.patch
d19f3db2dc743194dbb981ce6f936fabe316732a17412452c25bd3b56bd27758  recipe/info/recipe/patches/0006-Use-forward-lahs-on-windows.patch
c15b6ae28f29bf7ce2eb4cd67734af55cc26766380cf53393072ede6473d7793  recipe/info/recipe/patches/0007-dnn_backend_openvino-use-int64_t-for-ov_shape_t-dims.patch
PATCHES
    mkdir src
    tar -xzf ffmpeg-9.1.tar.gz --strip-components=1 -C src
    ln -s "$w/arm64/sdk/bin/glslc" tools/bin/glslc
    cd src
    for p in ../recipe/info/recipe/patches/0002-Revert-compat-Use-instead-of-for-rc.exe-options.patch \
        ../recipe/info/recipe/patches/0003-disable-gnu-windres.patch \
        ../recipe/info/recipe/patches/0004-Remove-private-requirements-to-help-downstream-compi.patch \
        ../recipe/info/recipe/patches/0005-Chromium-patches-for-qtwebengine.patch \
        ../recipe/info/recipe/patches/0006-Use-forward-lahs-on-windows.patch \
        ../recipe/info/recipe/patches/0007-dnn_backend_openvino-use-int64_t-for-ov_shape_t-dims.patch; do
        patch -p1 -s < "$p"
    done
    sed -i '' 's/-Wl,-single_module//g' configure
    exit 0
fi
[[ $a == arm64 || $a == intel ]] || exit 2
[[ ! -e $a/obj && ! -e $a/staged ]] || { echo "Use a fresh build directory" >&2; exit 1; }
[[ -x tools/bin/glslc && -f $a/sdk/lib/libssl.3.dylib ]] || exit 1
sdk=$w/$a/sdk
export PATH="$w/tools/bin:/usr/bin:/bin:/usr/sbin:/sbin"
export PKG_CONFIG_LIBDIR="$sdk/lib/pkgconfig:$sdk/share/pkgconfig"
export PKG_CONFIG_PATH="$PKG_CONFIG_LIBDIR"
if [[ $a = arm64 ]]; then
 cpu=arm64; min=13.0; flags=(--enable-neon --enable-libopenvino)
else
 cpu=x86_64; min=11.0; flags=(--disable-libopenvino --enable-cross-compile --host-cc=clang --x86asmexe=nasm)
fi
export MACOSX_DEPLOYMENT_TARGET=$min
# The configure probe for zlib resolves @loader_path/../lib.
export TMPDIR="$sdk"
if [[ -n ${METAL_BIN:-} ]]; then
    export PATH="$METAL_BIN:$PATH"
    flags+=(--metalcc=metal --metallib=metallib)
    metal -v
else
    # The optional Metal deinterlacer is unavailable with Command Line Tools alone.
    xcrun -sdk macosx metal -v || flags+=(--disable-metal)
fi
export CFLAGS="-arch $cpu -mmacosx-version-min=$min -I$sdk/include -ffile-prefix-map=$w=. -Wno-error=deprecated-declarations"
export CXXFLAGS="$CFLAGS"
export LDFLAGS="-arch $cpu -mmacosx-version-min=$min -L$sdk/lib -Wl,-rpath,@loader_path/../lib -Wl,-headerpad_max_install_names"
mkdir -p "$a/obj"
cd "$a/obj"
"$w/src/configure" --prefix=/usr/local --install-name-dir=@rpath --arch="$cpu" --target-os=darwin --cc=clang --cxx=clang++ --pkg-config=pkg-config.bin \
    --disable-decoder=hevc,imm5 --disable-encoder=hevc_videotoolbox,hevc_vulkan --disable-hwaccel=hevc_videotoolbox,hevc_vulkan \
    --disable-filter=transpose_vt --disable-doc --disable-debug --disable-libopenh264 --disable-gpl --disable-nonfree --enable-pic --enable-shared --disable-static --enable-version3 \
    --enable-openssl --enable-demuxer=dash --enable-hardcoded-tables --enable-libfreetype --enable-libharfbuzz --enable-libfontconfig \
    --enable-libdav1d --enable-videotoolbox --disable-gnutls --enable-libvpx --enable-libass --enable-libplacebo --enable-pthreads \
    --enable-libmp3lame --enable-libaom --enable-libsvtav1 --enable-libxml2 --enable-zlib \
    --enable-libvorbis --enable-libopus --enable-librsvg --enable-libjxl --enable-libwebp --disable-ffplay --enable-vulkan "${flags[@]}"
grep -q '^#define CONFIG_LIBOPENH264 0$' config.h
grep -q '^#define CONFIG_H264_DECODER 1$' config_components.h
grep -q '^#define CONFIG_APV_VULKAN_ENCODER 1$' config_components.h
grep -q '^#define CONFIG_HEVC_DECODER 0$' config_components.h
if grep -E '^#define CONFIG_.*(HEVC|X265).*_(DECODER|ENCODER|HWACCEL) 1$' config_components.h; then exit 1; fi
if [[ -n ${METAL_BIN:-} ]]; then
    make -j6 METALCC="metal -fmodules-cache-path=$w/$a/modules"
    make METALCC="metal -fmodules-cache-path=$w/$a/modules" DESTDIR="$w/$a/staged" install
else
    make -j6
    make DESTDIR="$w/$a/staged" install
fi
