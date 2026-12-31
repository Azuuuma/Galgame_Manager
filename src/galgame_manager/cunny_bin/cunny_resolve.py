#!/usr/bin/env python3
"""Desktop-mode CuNNy display resolution, shader resolver, and engine/DX detector.

Adapted from Decky-Galgame-CuNNy for standalone desktop use in Galgame_Manager
(Game Mode, Steam VDF scanning, and Decky plugin integration removed).
"""

from __future__ import annotations

import glob
import json
import os
import re
import subprocess
import sys

# =============================================================================
# 1. Constants & Engine Detection Signatures
# =============================================================================

DX_REGEX = re.compile(
    rb"(?<![a-zA-Z0-9_])(ddraw|d3d8|d3dim700|d3dim|d3d9|d3dx9_\d+|d3d10|d3d11|d3d12|dxgi|opengl32|vulkan-1)\.dll",
    re.IGNORECASE,
)

SKIP_EXE_WORDS = (
    "unins",
    "setup",
    "config",
    "crash",
    "redist",
    "dxsetup",
    "vc_redist",
    "updater",
    "helper",
)

SKIP_DLL_PREFIXES = (
    "vcruntime",
    "msvcp",
    "msvcr",
    "ucrtbase",
    "api-ms-",
    "concrt",
    "vcomp",
    "steam_api",
    "d3dcompiler",
    "xaudio",
    "xinput",
    "x3daudio",
    "libogg",
    "libvorbis",
    "vorbis",
    "ogg",
    "avcodec",
    "avformat",
    "avutil",
    "swscale",
    "swresample",
    "libpng",
    "zlib",
    "libcurl",
    "libcrypto",
    "libssl",
    "openal",
    "fmod",
    "bass",
    "bink",
    "dbghelp",
    "symsrv",
    "icu",
    "qt5",
    "qt6",
    "ffmpeg",
)

ARCHIVE_SNIFF_EXTS = {
    ".pak",
    ".arc",
    ".dat",
    ".bin",
    ".pac",
    ".pck",
    ".pack",
    ".lib",
    ".xp3",
    ".rpa",
    ".pfs",
    ".ypf",
    ".cpz",
    ".afa",
    ".mpk",
    ".gxp",
    ".ykc",
    ".noa",
    ".lpk",
    ".iga",
    ".npa",
    ".alf",
    ".war",
    ".int",
    ".mrg",
    ".rgssad",
    ".rgss2a",
    ".rgss3a",
    ".vfs",
    ".aos",
    ".xfl",
    ".paz",
    ".fpk",
    ".odn",
    ".bun",
    ".dxa",
    ".alp",
    ".nsa",
    ".sar",
    ".pk",
    ".p",
}

MAX_ARCHIVE_SNIFF_FILES = 40

LEGACY_ENGINES = {
    "AVG32",
    "rUGP",
    "RealLive",
    "Majiro",
    "SOFTPAL",
    "NScripter / ONScripter / Ponscripter",
    "LiveMaker",
    "LC-ScriptEngine",
    "Nexton LikeC",
    "ShiinaRio",
    "SystemNNN",
    "Silky's / AiWin",
    "Active Soft (AOS)",
    "F&C (FA2 / AdvWin32)",
    "C's ware",
    "Ivory / System-Epsilon",
    "KID / SDR",
    "U-Me SOFT",
    "Studio e.go!",
    "Bruns",
    "Xuse",
    "GsWin / GSD",
    "Cyberworks / TinkerBell",
    "NekoSDK / NekoPack",
    "SoftHouseChara",
    "Tmr-Hiro",
    "SystemAoi",
    "Valkyria",
    "Selen / NekoNeko",
    "Interheart",
    "AIMS",
}

# Ordered from higher specificity to broader fallbacks (79 engines total)
ENGINE_RULES = (
    (
        "Light.vn",
        lambda n, e: (
            "lightvn.exe" in n
            or "light.vn.exe" in n
            or "vndat.pak" in n
            or "vndata.pak" in n
            or ".mcdat" in e
            or ".vndat" in e
            or any("lightvn" in x or "light_vn" in x for x in n)
            or (
                "config" in n
                and "settings.xml" in n
                and ("data" in n or "scripts" in n)
                and ("sdl2.dll" in n or "fmod.dll" in n or "fmodstudio.dll" in n or "liblightvn.so" in n)
            )
        ),
    ),
    (
        "Kirikiri SDL2",
        lambda n, e: (
            "krkrsdl2.exe" in n
            or "krkrsdl2" in n
            or any("krkrsdl2" in x for x in n)
            or (".xp3" in e and ("sdl2.dll" in n or "libsdl2-2.0.so.0" in n))
        ),
    ),
    (
        "Kirikiri Z",
        lambda n, e: (
            any("krkrz" in x for x in n)
            or "krkrz.cf" in n
            or "k2compat.dll" in n
            or "kztouch.dll" in n
            or "steamdrawdevice.dll" in n
            or (".xp3" in e and ("libegl.dll" in n or "libglesv2.dll" in n))
        ),
    ),
    (
        "Kirikiri 2",
        lambda n, e: (
            ".xp3" in e
            or "krmovie.dll" in n
            or "krflash.dll" in n
            or "krdevui.dll" in n
            or "config.tjs" in n
            or "startup.tjs" in n
            or any("krkr" in x for x in n)
        ),
    ),
    (
        "Artemis",
        lambda n, e: (
            ".pfs" in e
            or "pfs.hdr" in n
            or "artemis.ini" in n
            or any(re.match(r"^(?:root|patch)\.pfs(?:\.\d{3})?$", x) for x in n)
        ),
    ),
    (
        "Ren'Py",
        lambda n, e: (
            "renpy" in n
            or ".rpa" in e
            or ".rpyc" in e
            or "librenpy.so" in n
            or ("game" in n and ("gui.rpy" in n or "script.rpy" in n or "options.rpy" in n))
        ),
    ),
    (
        "Unity",
        lambda n, e: (
            "unityplayer.dll" in n
            or "unitycrashhandler64.exe" in n
            or "unitycrashhandler32.exe" in n
            or "libunity.so" in n
            or "unityplayer.so" in n
            or "il2cpp_data" in n
            or ("managed" in n and "unityengine.dll" in n)
        ),
    ),
    (
        "WebGAL",
        lambda n, e: (
            "webgal" in n
            or any("webgal" in x for x in n)
            or ("game" in n and "config.txt" in n and "scene" in n and "figure" in n and "background" in n)
        ),
    ),
    (
        "BKEngine",
        lambda n, e: (
            ".bkarc" in e
            or ".bkscr" in e
            or ".bkbin" in e
            or "bkengine.exe" in n
            or "bkengine.dll" in n
            or "main.bkscr" in n
            or any("bkengine" in x for x in n)
        ),
    ),
    (
        "Visual Novel Maker",
        lambda n, e: (
            "vnmake" in n
            or any("visualnovelmaker" in x for x in n)
            or ("data" in n and "resources" in n and "gsdata" in n)
            or ("nw.exe" in n and "data" in n and "summary.json" in n and "game.json" in n)
        ),
    ),
    (
        "Tyrano / NW.js",
        lambda n, e: (
            "tyrano" in n
            or "tyranoscript.js" in n
            or any("tyrano" in x for x in n)
            or ("nw.exe" in n and ("package.nw" in n or "nw.dll" in n or "nw_elf.dll" in n))
        ),
    ),
    (
        "WOLF RPG Editor",
        lambda n, e: (
            ".wolf" in e
            or "data.wolf" in n
            or "gamebasic.wolf" in n
            or "guru2.dll" in n
        ),
    ),
    (
        "SRPG Studio",
        lambda n, e: (
            "data.dts" in n
            or "runtime.rts" in n
            or any("srpgstudio" in x for x in n)
            or (".dts" in e and "game.ini" in n)
        ),
    ),
    (
        "RPG Maker",
        lambda n, e: (
            "rpg_rt.exe" in n
            or "game.rgssad" in n
            or "game.rgss2a" in n
            or "game.rgss3a" in n
            or any(x.startswith("rgss") and x.endswith(".dll") for x in n)
            or ("www" in n and "rpg_core.js" in n)
            or ("js" in n and ("rmmz_core.js" in n or "rpg_core.js" in n))
        ),
    ),
    (
        "Electron / HTML5 VN",
        lambda n, e: (
            ("resources" in n and ("app.asar" in n or "electron.asar" in n))
            or "electron.exe" in n
            or ("resources.pak" in n and "icudtl.dat" in n and ("index.html" in n or "app.asar" in n))
            or ("libffmpeg.so" in n and "chrome_100_percent.pak" in n)
        ),
    ),
    (
        "DxLib",
        lambda n, e: (
            ".dxa" in e
            or "dxlib.dll" in n
            or "dxlib_x64.dll" in n
            or any(x.startswith("dxlib") and x.endswith(".dll") for x in n)
        ),
    ),
    (
        "Godot",
        lambda n, e: (
            any("godot" in x for x in n)
            or "project.godot" in n
            or (".pck" in e and "godot.pck" in n)
        ),
    ),
    (
        "Unreal Engine",
        lambda n, e: (
            any(x.startswith("ue4") or x.startswith("ue5") for x in n)
            or ("engine" in n and "binaries" in n and (".pak" in e or ".ucas" in e or ".utoc" in e))
        ),
    ),
    (
        "SiglusEngine",
        lambda n, e: (
            "siglusengine.exe" in n
            or "siglusengine2.exe" in n
            or "scene.pck" in n
            or "gameexe.dat" in n
            or ".omv" in e
            or any(x.startswith("siglusengine") for x in n)
        ),
    ),
    (
        "RealLive",
        lambda n, e: (
            "reallive.exe" in n
            or "realliveen.exe" in n
            or "reallive_en.exe" in n
            or ".g00" in e
            or ".nwa" in e
            or ".ovk" in e
            or ".koe" in e
            or ("seen.txt" in n and ".pdt" not in e)
        ),
    ),
    (
        "AVG32",
        lambda n, e: (
            "avg32.exe" in n
            or "avg3216m.exe" in n
            or "avg3217m.exe" in n
            or any(x.startswith("avg32") and x.endswith(".exe") for x in n)
            or ".pdt" in e
            or ("gameexe.ini" in n and "pdt" in n)
        ),
    ),
    (
        "rUGP",
        lambda n, e: (
            "rugp.exe" in n
            or "univui.dll" in n
            or "vm60.dll" in n
            or ".rio" in e
            or ".r64" in e
            or ".r32" in e
            or any(x.startswith("rugp") for x in n)
            or any(x.startswith("muvluv") and x.endswith(".exe") for x in n)
        ),
    ),
    (
        "LucaSystem",
        lambda n, e: (
            ("files.pak" in n and "script.pak" in n)
            or any(ext in e for ext in (".cz0", ".cz1", ".cz2", ".cz3", ".cz4"))
            or "lucasystem.exe" in n
            or ("pak" in n and "info.txt" in n and "script.pak" in n)
        ),
    ),
    (
        "Leaf / Aquaplus",
        lambda n, e: (
            "wa2.exe" in n
            or ("bak.pak" in n and "char.pak" in n)
            or ("fnt.pak" in n and "scr.pak" in n)
            or ".lac" in e
            or ".lgf" in e
        ),
    ),
    (
        "BGI / Ethornell",
        lambda n, e: (
            "bgi.exe" in n
            or "bgi.gdb" in n
            or "sysgrp.arc" in n
            or "sysprg.arc" in n
            or "bgi.dll" in n
            or "ethornell.exe" in n
            or "data01000.arc" in n
            or "._bp" in e
        ),
    ),
    (
        "CatSystem2",
        lambda n, e: (
            "cs2.exe" in n
            or ".hg3" in e
            or ".hg2" in e
            or ".cst" in e
            or (".int" in e and ("zt.dll" in n or ".fes" in e or "scene.int" in n or "image.int" in n))
        ),
    ),
    (
        "Majiro",
        lambda n, e: (
            "majiro.ini" in n
            or ".mjres" in e
            or ".rct" in e
            or ".rc8" in e
            or ".mjo" in e
            or ("data.arc" in n and "stream.arc" in n)
            or ("scenario.arc" in n and "voice.arc" in n and "fastdata.arc" in n)
        ),
    ),
    (
        "SOFTPAL",
        lambda n, e: (
            "pal.dll" in n
            or "pal.ini" in n
            or "pgd.dll" in n
            or ".pgd" in e
            or ("script.src" in n and ".pac" in e)
            or ("text.dat" in n and "script.src" in n)
        ),
    ),
    (
        "YU-RIS",
        lambda n, e: ".ypf" in e or ".ybn" in e or ".ycg" in e or "yuris.exe" in n,
    ),
    (
        "Silky's / AiWin",
        lambda n, e: (
            ("mes.arc" in n and "chip.arc" in n)
            or any("ai6win" in x or "ai5win" in x or "silky" in x for x in n)
            or ".akb" in e
            or ".gp4" in e
        ),
    ),
    (
        "AdvHD / WillPlus",
        lambda n, e: (
            "advhd.exe" in n
            or "rio.arc" in n
            or "wsc.arc" in n
            or "rio.ini" in n
            or ".pna" in e
            or ".mos" in e
            or ("chip.arc" in n and ("scr.arc" in n or "bgm.arc" in n or "se.arc" in n))
        ),
    ),
    (
        "QLIE",
        lambda n, e: (
            "key.fkey" in n
            or ".abmp" in e
            or (
                ".pack" in e
                and (
                    "gamedata" in n
                    or "bup.pack" in n
                    or "bg.pack" in n
                    or "script.pack" in n
                    or "data0.pack" in n
                )
            )
        ),
    ),
    (
        "CMVS",
        lambda n, e: (
            ".cpz" in e
            or "cmvs32.exe" in n
            or "cmvs64.exe" in n
            or "cmvs.exe" in n
            or ".pb3" in e
            or ".ps3" in e
        ),
    ),
    (
        "ExHIBIT",
        lambda n, e: "resident.dll" in n or ".rld" in e or ".gyu" in e or "exhibit.exe" in n,
    ),
    (
        "System4 (AliceSoft)",
        lambda n, e: (
            "system40.ini" in n
            or "alicestart.ini" in n
            or "alice.ini" in n
            or ".afa" in e
            or ".ald" in e
            or ".ain" in e
            or ".alk" in e
            or ".qnt" in e
            or ".ajp" in e
        ),
    ),
    (
        "Eushully (AGERC)",
        lambda n, e: (
            ".alf" in e
            or ".agf" in e
            or any(x in n for x in ("sys5ini.bin", "sys4ini.bin", "sys3ini.bin", "age.exe"))
        ),
    ),
    (
        "Nitroplus (N2System)",
        lambda n, e: ".npa" in e or "n2system.dll" in n or ("nss" in n and ".npk" in e),
    ),
    (
        "MAGES. / 5pb.",
        lambda n, e: (
            "c0data.cpk" in n
            or (
                ".mpk" in e
                and any(
                    x in n
                    for x in ("script.mpk", "bg.mpk", "bgm.mpk", "chara.mpk", "system.mpk", "voice.mpk")
                )
            )
        ),
    ),
    (
        "Innocent Grey",
        lambda n, e: ".iga" in e or "igengine.exe" in n,
    ),
    (
        "Lucifen",
        lambda n, e: ".lpk" in e or ".elg" in e,
    ),
    (
        "Favorite (FVP)",
        lambda n, e: ".hcb" in e or ".nvsg" in e,
    ),
    (
        "Circus",
        lambda n, e: ".crx" in e or ("advdata" in n and (".pck" in e or ".mes" in e)),
    ),
    (
        "NeXAS",
        lambda n, e: (
            ("fnt.pac" in n and "grp.pac" in n)
            or ("script.pac" in n and "grp.pac" in n and "se.pac" in n)
            or ".nexas" in e
        ),
    ),
    (
        "Entis GLS",
        lambda n, e: (
            ".noa" in e
            or ".eri" in e
            or ".mio" in e
            or "eri.dll" in n
            or "gls.dll" in n
            or "entisgls.dll" in n
        ),
    ),
    (
        "Malie",
        lambda n, e: (
            "malie.ini" in n
            or "malie.exe" in n
            or ".mgf" in e
            or ("data0.lib" in n and "data1.lib" in n)
        ),
    ),
    (
        "ShiinaRio",
        lambda n, e: ".war" in e or ".s25" in e or "shiinario.dll" in n,
    ),
    (
        "SystemNNN",
        lambda n, e: "nnnconfig.exe" in n or "nnndir" in n or ".dwq" in e,
    ),
    (
        "AZSystem",
        lambda n, e: ".asb" in e or ".cpb" in e or "azsystem.ini" in n,
    ),
    (
        "Escude",
        lambda n, e: (
            ("voc.bin" in n and "gfx.bin" in n and "bgm.bin" in n)
            or "escude.ini" in n
            or ".esf" in e
        ),
    ),
    (
        "PJADV",
        lambda n, e: (
            "gamdat.pak" in n
            or "gamedat.pak" in n
            or ("graphic.pak" in n and "scenario.pak" in n)
            or ".epa" in e
        ),
    ),
    (
        "LC-ScriptEngine",
        lambda n, e: "lcsebody.exe" in n or "lcse.ini" in n or (".snx" in e and ".lst" in e),
    ),
    (
        "Nexton LikeC",
        lambda n, e: (
            ".snt" in e
            or any("nexton" in x or "likec" in x for x in n)
            or ("bgm.lst" in n and "bgm.dat" in n)
            or ("grp.lst" in n and "grp.dat" in n)
        ),
    ),
    (
        "Atelier Kaguya",
        lambda n, e: (
            ".alp" in e
            or ".ap3" in e
            or ".ap2" in e
            or ".ap0" in e
            or ("message.dat" in n and "arc0.arc" in n)
            or ("ari.arc" in n and "scr.arc" in n)
        ),
    ),
    (
        "NScripter / ONScripter / Ponscripter",
        lambda n, e: (
            "arc.nsa" in n
            or "arc1.nsa" in n
            or "nscript.dat" in n
            or "nscr.exe" in n
            or "onscripter.exe" in n
            or "ponscr.exe" in n
            or "ponscripter.exe" in n
            or ".nsa" in e
            or ".sar" in e
        ),
    ),
    (
        "LiveMaker",
        lambda n, e: ".gal" in e or ".lsb" in e or ".lpm" in e or "livemaker.exe" in n,
    ),
    (
        "YukaSystem2",
        lambda n, e: ".ykc" in e or ".ykg" in e or ".yks" in e or "yukasystem.ini" in n,
    ),
    (
        "Musica (minori)",
        lambda n, e: ".paz" in e or "musica.exe" in n,
    ),
    (
        "GsWin / GSD",
        lambda n, e: (
            ".gsd" in e
            or ".gsx" in e
            or ".gsp" in e
            or "gswin.exe" in n
            or any("gswin" in x for x in n)
            or ("scw.pak" in n and "grp.pak" in n)
        ),
    ),
    (
        "Liar-soft",
        lambda n, e: ".xfl" in e or ".wcg" in e or ".lwg" in e or ".gsc" in e,
    ),
    (
        "Astronauts (GXP)",
        lambda n, e: ".gxp" in e,
    ),
    (
        "Propeller",
        lambda n, e: (
            ".mgr" in e
            or ".mpx" in e
            or ("msc.mpk" in n and "grp.mpk" in n)
            or any("propeller" in x for x in n)
        ),
    ),
    (
        "Cyberworks / TinkerBell",
        lambda n, e: (
            (".d00" in e and ".d01" in e)
            or ".b00" in e
            or ("arc0.dat" in n and "arc1.dat" in n and "arc0.idx" in n)
            or "bell.exe" in n
            or any("cyberworks" in x or "tinkerbell" in x for x in n)
        ),
    ),
    (
        "F&C (FA2 / AdvWin32)",
        lambda n, e: (
            ".mr2" in e
            or ".mrg" in e
            or "advwin32.exe" in n
            or "fa2.exe" in n
            or any("advwin32" in x for x in n)
        ),
    ),
    (
        "NekoSDK / NekoPack",
        lambda n, e: (
            any("nekosdk" in x or "nekopack" in x for x in n)
            or ("system.pak" in n and "script.pak" in n and "voice.pak" in n and "graphic.pak" in n)
        ),
    ),
    (
        "Active Soft (AOS)",
        lambda n, e: ".aos" in e,
    ),
    (
        "Bruns",
        lambda n, e: (
            ".ebm" in e
            or ".eenc" in e
            or "bruns.exe" in n
            or any("bruns" in x for x in n)
            or ("e_data.pak" in n and "e_cg.pak" in n)
        ),
    ),
    (
        "Xuse",
        lambda n, e: ".xarc" in e or ".wag" in e or ".4ag" in e or "xuse.ini" in n,
    ),
    (
        "Studio e.go!",
        lambda n, e: (
            ".ego" in e
            or ".egp" in e
            or "ego.ini" in n
            or any("studioego" in x or "egosys" in x for x in n)
        ),
    ),
    (
        "SoftHouseChara",
        lambda n, e: ".bun" in e or ".daf" in e or "shc.ini" in n,
    ),
    (
        "Tmr-Hiro",
        lambda n, e: (
            ".grd" in e
            or ("grd.pac" in n and "snr.pac" in n)
            or ("cg.pac" in n and "snr.pac" in n)
            or any("tmr-hiro" in x or "tmrhiro" in x for x in n)
        ),
    ),
    (
        "Ivory / System-Epsilon",
        lambda n, e: (
            "fscript.pk" in n
            or "fgraph.pk" in n
            or "fvoice.pk" in n
            or any("ivory" in x or "system_e" in x for x in n)
        ),
    ),
    (
        "SystemAoi",
        lambda n, e: (
            "aoi.exe" in n
            or "aoibox.exe" in n
            or ".aog" in e
            or ".iph" in e
            or (".vfs" in e and ("script.vfs" in n or "bg.vfs" in n or "cg.vfs" in n))
            or any("systemaoi" in x or "aoibox" in x for x in n)
        ),
    ),
    (
        "KID / SDR",
        lambda n, e: (
            ".waf" in e
            or ".cps" in e
            or ".prt" in e
            or "sdr.exe" in n
            or "kid.ini" in n
            or ("script.dat" in n and "bg.dat" in n and "chara.dat" in n and "sys.dat" in n)
        ),
    ),
    (
        "C's ware",
        lambda n, e: ".dl1" in e or ".da1" in e or "dl1.arc" in n or any("csware" in x for x in n),
    ),
    (
        "Valkyria",
        lambda n, e: (
            ".odn" in e
            or ".mg2" in e
            or "data01.odn" in n
            or any("valkyria" in x and x.endswith(".dll") for x in n)
        ),
    ),
    (
        "U-Me SOFT",
        lambda n, e: (
            ".gr2" in e
            or ("bgm.pk" in n and "cg.pk" in n)
            or "ums.ini" in n
            or any("umesoft" in x for x in n)
        ),
    ),
    (
        "Interheart",
        lambda n, e: ".fpk" in e or ".kg" in e,
    ),
    (
        "Selen / NekoNeko",
        lambda n, e: (
            ".gpc" in e
            or ".sdat" in e
            or "neko.ini" in n
            or any("nekoneko" in x or "selen" in x for x in n)
        ),
    ),
    (
        "AIMS",
        lambda n, e: (
            ".aims" in e
            or "aims.exe" in n
            or "aims.dll" in n
            or (".mus" in e and ".p" in e)
            or ("engine.dll" in n and "script.p" in n)
        ),
    ),
)

ARCHIVE_MAGIC_SIGNATURES = (
    (b"XP3\r\n \n\x1a\x8b\x67\x01", "Kirikiri 2"),
    (b"RPA-", "Ren'Py"),
    (b"pf8", "Artemis"),
    (b"pf6", "Artemis"),
    (b"NEKOPACK", "NekoSDK / NekoPack"),
    (b"BurikoCompiledScript", "BGI / Ethornell"),
    (b"BURIKO ARC20", "BGI / Ethornell"),
    (b"PackFile    ", "BGI / Ethornell"),
    (b"GXP\x00", "Astronauts (GXP)"),
    (b"YKC001", "YukaSystem2"),
    (b"FilePackVer", "QLIE"),
    (b"CPZ5", "CMVS"),
    (b"CPZ6", "CMVS"),
    (b"CPZ7", "CMVS"),
    (b"AFAH", "System4 (AliceSoft)"),
    (b"MPK\x00", "MAGES. / 5pb."),
    (b"YPF\x00", "YU-RIS"),
    (b"KIF\x00", "CatSystem2"),
    (b"MajiroArcV", "Majiro"),
    (b"LEAFPACK", "Leaf / Aquaplus"),
    (b"IGA0", "Innocent Grey"),
    (b"LPK1", "Lucifen"),
    (b"Entis\x1a\x00\x00", "Entis GLS"),
    (b"LIBP", "Malie"),
    (b"LIBU", "Malie"),
    (b"NPA\x01", "Nitroplus (N2System)"),
    (b"WARC 1.", "ShiinaRio"),
    (b"GAMEDAT PAC", "PJADV"),
    (b"ESC-ARC", "Escude"),
    (b"DataPack5", "GsWin / GSD"),
    (b"S5IC", "Eushully (AGERC)"),
    (b"S4IC", "Eushully (AGERC)"),
    (b"WFL1", "Atelier Kaguya"),
    (b"mrg0", "F&C (FA2 / AdvWin32)"),
    (b"RGSSAD\x00", "RPG Maker"),
    (b"GDPC", "Godot"),
)

ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]")


# =============================================================================
# 2. Engine & DirectX Detection Pipeline
# =============================================================================


def _scan_dx_in_file(path: str) -> set[str]:
    found: set[str] = set()
    try:
        with open(path, "rb") as f:
            chunk = f.read(16 * 1024 * 1024)
        for m in DX_REGEX.finditer(chunk):
            tok = m.group(1).decode("ascii").lower()
            if tok.startswith("d3dx9_"):
                tok = "d3d9"
            found.add(tok)
    except Exception:
        pass
    return found


def _identify_engine(names: set[str], exts: set[str]) -> str:
    for engine_name, matcher in ENGINE_RULES:
        if matcher(names, exts):
            return engine_name
    return ""


def _sniff_archive_magic(archive_paths: list[str]) -> str:
    for path in archive_paths[:MAX_ARCHIVE_SNIFF_FILES]:
        try:
            with open(path, "rb") as f:
                head = f.read(32)
                if len(head) < 3:
                    continue
                for sig, engine_name in ARCHIVE_MAGIC_SIGNATURES:
                    if len(sig) >= 6:
                        if sig in head:
                            return engine_name
                    elif head.startswith(sig):
                        return engine_name

                f.seek(0, os.SEEK_END)
                size = f.tell()
                if size > 64:
                    f.seek(max(0, size - 64))
                    tail = f.read(64)
                    if b"FilePackVer" in tail:
                        return "QLIE"
        except OSError:
            continue
    return ""


def empty_detect_result() -> dict[str, object]:
    return {
        "found": False,
        "engine": "",
        "dx": "",
        "recommendWineD3D": False,
    }


def detect_engine_and_dx(game_dir: str, primary_exe: str = "") -> dict[str, object]:
    """Detect visual novel engine and DirectX API to recommend WineD3D for legacy titles."""
    if not game_dir or not os.path.isdir(game_dir):
        return empty_detect_result()

    names: set[str] = set()
    exts: set[str] = set()
    exes: list[tuple[int, str]] = []
    dlls: list[tuple[int, str]] = []
    archive_candidates: list[tuple[int, int, str]] = []

    count = 0
    base_depth = game_dir.rstrip(os.sep).count(os.sep)
    for root, dirs, files in os.walk(game_dir):
        depth = root.rstrip(os.sep).count(os.sep) - base_depth
        if depth >= 2:
            dirs[:] = []
        for d in dirs:
            names.add(d.lower())
        for fn in files:
            count += 1
            if count > 1500:
                break
            low = fn.lower()
            names.add(low)
            _, ext = os.path.splitext(low)
            if ext:
                exts.add(ext)
            full = os.path.join(root, fn)
            if ext == ".exe" and depth <= 1:
                if not any(skip in low for skip in SKIP_EXE_WORDS):
                    try:
                        exes.append((os.path.getsize(full), full))
                    except OSError:
                        pass
            elif ext in (".dll", ".r64", ".r32") and depth <= 1:
                if not low.startswith(SKIP_DLL_PREFIXES):
                    try:
                        sz = os.path.getsize(full)
                        if 4096 <= sz <= 16 * 1024 * 1024:
                            dlls.append((sz, full))
                    except OSError:
                        pass
            elif ext in ARCHIVE_SNIFF_EXTS and len(archive_candidates) < MAX_ARCHIVE_SNIFF_FILES * 2:
                try:
                    sz = os.path.getsize(full)
                    if sz >= 16:
                        archive_candidates.append((depth, -sz, full))
                except OSError:
                    pass
        if count > 1500:
            break

    engine = _identify_engine(names, exts)
    if not engine and archive_candidates:
        archive_candidates.sort()
        engine = _sniff_archive_magic([p for _, _, p in archive_candidates])

    dx_hits: set[str] = set()
    scan_targets: list[str] = []
    if primary_exe and os.path.isfile(primary_exe):
        scan_targets.append(primary_exe)
    exes.sort(reverse=True)
    for _, p in exes[:3]:
        if p not in scan_targets:
            scan_targets.append(p)
    dlls.sort(reverse=True)
    for _, p in dlls[:15]:
        if p not in scan_targets:
            scan_targets.append(p)

    for target in scan_targets:
        dx_hits.update(_scan_dx_in_file(target))

    dx_label = ""
    recommend = False

    if dx_hits & {"d3d11", "d3d12", "dxgi"}:
        dx_label = "D3D11/DXGI"
        recommend = False
    elif dx_hits & {"vulkan-1"}:
        dx_label = "Vulkan"
        recommend = False
    elif dx_hits & {"d3d10"}:
        dx_label = "D3D10"
        recommend = False
    elif dx_hits & {"ddraw", "d3d8", "d3dim", "d3dim700"}:
        parts = []
        if "ddraw" in dx_hits:
            parts.append("DDraw")
        if dx_hits & {"d3d8", "d3dim", "d3dim700"}:
            parts.append("D3D8")
        dx_label = "/".join(parts)
        recommend = True
    elif dx_hits & {"d3d9"}:
        dx_label = "D3D9"
        recommend = engine in LEGACY_ENGINES
    elif "opengl32" in dx_hits:
        dx_label = "OpenGL"
        recommend = False
    elif engine in LEGACY_ENGINES:
        recommend = True

    return {
        "found": bool(engine or dx_label),
        "engine": engine,
        "dx": dx_label,
        "recommendWineD3D": recommend,
    }


# =============================================================================
# 3. Active Desktop Display Resolution Detection
# =============================================================================


def valid_res(w: int, h: int) -> bool:
    return 320 <= w <= 7680 and 240 <= h <= 4320


def _read_sysfs(path: str) -> str:
    with open(path, "r", encoding="utf-8", errors="ignore") as f:
        return f.read()


def _record_display_mode(
    name: str,
    w: int,
    h: int,
    ext: tuple[int, int] | None,
    edp: tuple[int, int] | None,
) -> tuple[tuple[int, int] | None, tuple[int, int] | None]:
    if not valid_res(w, h):
        return ext, edp
    if "edp" in name.lower():
        if w < h:
            w, h = h, w
        edp = (w, h)
    elif ext is None or w * h > ext[0] * ext[1]:
        ext = (w, h)
    return ext, edp


def _detect_from_kscreen() -> tuple[int, int] | None:
    if not os.environ.get("XDG_RUNTIME_DIR") or not (
        os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY")
    ):
        return None
    try:
        out = subprocess.check_output(
            ["kscreen-doctor", "-o"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2,
        )
    except Exception:
        return None

    clean = ANSI_ESCAPE_RE.sub("", out)
    ext: tuple[int, int] | None = None
    edp: tuple[int, int] | None = None
    cur_name = ""
    cur_enabled = False

    for line in clean.splitlines():
        m_out = re.match(r"^\s*Output:\s+\d+\s+(\S+)", line)
        if m_out:
            cur_name = m_out.group(1)
            cur_enabled = False
            continue
        low = line.strip().lower()
        if low == "enabled":
            cur_enabled = True
            continue
        if low == "disabled":
            cur_enabled = False
            continue
        if cur_enabled and "modes:" in low:
            m_cur = re.search(r"\b(\d{3,5})x(\d{3,5})@\d+(?:\.\d+)?(?:\*!?|!\*)", line)
            if m_cur:
                ext, edp = _record_display_mode(
                    cur_name, int(m_cur.group(1)), int(m_cur.group(2)), ext, edp
                )

    return ext or edp


def _detect_from_drm() -> tuple[int, int] | None:
    ext: tuple[int, int] | None = None
    edp: tuple[int, int] | None = None
    for st in sorted(glob.glob("/sys/class/drm/card*-*/status")):
        try:
            if _read_sysfs(st).strip() != "connected":
                continue
            d = os.path.dirname(st)
            en = os.path.join(d, "enabled")
            if os.path.isfile(en) and _read_sysfs(en).strip() != "enabled":
                continue
            mp = os.path.join(d, "modes")
            if not os.path.isfile(mp):
                continue
            lines = _read_sysfs(mp).splitlines()
            first_line = lines[0].strip() if lines else ""
            m = re.match(r"(\d{3,5})x(\d{3,5})", first_line)
            if not m:
                continue
            ext, edp = _record_display_mode(
                d, int(m.group(1)), int(m.group(2)), ext, edp
            )
        except Exception:
            pass
    return ext or edp


def _detect_from_xrandr(disp: str) -> tuple[int, int] | None:
    env = os.environ.copy()
    if disp:
        env["DISPLAY"] = disp
    try:
        out = subprocess.check_output(
            ["xrandr", "--current"],
            env=env,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=2,
        )
        ext: tuple[int, int] | None = None
        edp: tuple[int, int] | None = None
        cur_name = ""
        for line in out.splitlines():
            conn_m = re.match(r"^(\S+)\s+connected\b", line)
            if conn_m:
                cur_name = conn_m.group(1)
                continue
            if not line.startswith((" ", "\t")):
                cur_name = ""
                continue
            if "*" in line and cur_name:
                mode_m = re.search(r"\b(\d{3,5})x(\d{3,5})\b", line)
                if mode_m:
                    ext, edp = _record_display_mode(
                        cur_name, int(mode_m.group(1)), int(mode_m.group(2)), ext, edp
                    )
        if ext or edp:
            return ext or edp
        m = re.search(r"current\s+(\d{3,5})\s*x\s*(\d{3,5})", out)
        if m:
            w, h = int(m.group(1)), int(m.group(2))
            if valid_res(w, h):
                return w, h
    except Exception:
        pass
    return None


def detect_desktop_output_resolution() -> tuple[int, int]:
    """Detect the active desktop display resolution (KDE Wayland / X11 / DRM fallback)."""
    cur_disp = os.environ.get("DISPLAY", "")
    res = _detect_from_kscreen() or _detect_from_xrandr(cur_disp)
    if res is None and cur_disp != ":0":
        res = _detect_from_xrandr(":0")
    if res is None:
        res = _detect_from_drm() or (1920, 1080)
    w, h = res
    if not valid_res(w, h):
        return (1920, 1080)
    return w, h


# =============================================================================
# 4. CLI Entry Point for cunny-run
# =============================================================================


def _find_app_settings_file() -> str:
    xdg = os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share")
    cand = os.path.join(xdg, "Galgame_Manager", "settings.json")
    return cand if os.path.isfile(cand) else ""


def normalize_shader_model(raw: str) -> tuple[str, str]:
    key = (raw or "").strip().lower()
    if key in ("8x32-nvl", "8x32", "cunny-8x32-nvl"):
        return "8x32-NVL", "cunny-8x32-nvl"
    if key in ("fast-nvl", "fast", "cunny-fast-nvl"):
        return "Fast-NVL", "cunny-fast-nvl"
    return "4x16-NVL", "cunny-4x16-nvl"


def _cli_resolve_launch() -> int:
    settings_file = _find_app_settings_file()
    settings_model = ""
    if settings_file:
        try:
            with open(settings_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                val = data.get("game_shader")
                if isinstance(val, str):
                    settings_model = val.strip()
        except Exception:
            pass

    if os.environ.get("CUNNY_MODEL_FORCE"):
        model_raw = os.environ["CUNNY_MODEL_FORCE"]
        model_source = "force"
    elif settings_model:
        model_raw = settings_model
        model_source = "settings"
    elif os.environ.get("CUNNY_MODEL"):
        model_raw = os.environ["CUNNY_MODEL"]
        model_source = "env"
    else:
        model_raw = "4x16-NVL"
        model_source = "fallback"

    model_label, filter_name = normalize_shader_model(model_raw)
    w_out, h_out = detect_desktop_output_resolution()

    fields = [
        model_label,
        filter_name,
        model_source,
        settings_file or "none",
        str(w_out),
        str(h_out),
    ]
    print("\t".join(fields))
    return 0


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "resolve":
        sys.exit(_cli_resolve_launch())
    sys.exit(1)
