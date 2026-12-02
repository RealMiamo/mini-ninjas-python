'use strict';
/* MN Dev Console — INTERNAL D3D9 overlay (drawn inside the game's own frame, the way
   trainers/ESP draw). No separate window => nothing to steal focus or fight fullscreen.
   C = open, ESC = close. While open, mouse + keyboard input to the game is fully blocked.

   How it works (see Tools/dev_terminal.py, the standalone that proved this out):
   - Hook IDirect3DDevice9::EndScene (vtbl 42); draw only on the pass whose render target ==
     the backbuffer (game is D3DCREATE_MULTITHREADED -> EndScene runs on several threads).
   - Draw text with ID3DXFont (system d3dx9_43.dll); DrawTextW (vtbl 15) with a NULL sprite
     saves/restores ALL device state internally -> no manual state block, no render corruption.
   - Block input: MN reads movement via Win32 GetAsyncKeyState/GetKeyState AND DirectInput
     buffered (GetDeviceData). Zero those while open; our own key reads pass via the S.poll flag.
     On open, inject synthetic key-UP events so keys held across the open (e.g. W) get released. */

(function () {
  if (globalThis.__mnDevConsoleInit) return;
  globalThis.__mnDevConsoleInit = true;

  var PS = Process.pointerSize;
  function log(m) { send({ type: 'dc_info', msg: m }); }
  /* ---------- CRASH REPORTER ----------------------------------------------------------------
     Three times today a copy died on the frame AFTER a console command returned, taking the
     evidence with it: `p2 build` logged "COMPLETE, returning to the game loop" and the process
     ended 30ms later. "Crashed" is not a finding -- the faulting instruction is, and that same
     technique is what turned the invisible-body mystery into a named field (m_pBoneModify) earlier.

     So log the fault before the process goes. Returns false, so the game's own handling is
     unchanged and this cannot alter behaviour; one-shot, so a fault storm cannot flood the log. */
  try {
    var dcFaultSeen = false;
    Process.setExceptionHandler(function (det) {
      if (dcFaultSeen) return false;
      dcFaultSeen = true;
      try {
        var pc = det.context ? ('' + det.context.pc) : '?';
        var ad = (det.memory && det.memory.address) ? ('' + det.memory.address) : '?';
        var op = (det.memory && det.memory.operation) ? det.memory.operation : '?';
        log('*** FAULT: ' + det.type + '  pc=' + pc + '  ' + op + ' ' + ad);
        /* the registers name the object it died on, which is the point of all this */
        if (det.context) {
          var c = det.context;
          log('    eax=' + c.eax + ' ecx=' + c.ecx + ' edx=' + c.edx + ' ebx=' + c.ebx +
              ' esi=' + c.esi + ' edi=' + c.edi + ' esp=' + c.esp + ' ebp=' + c.ebp);
        }
        /* WHICH OF OUR CALLS WAS IT INSIDE? p2Where is maintained for exactly this. These lines
           cost nothing until something faults, and without them a crash is guesswork. */
        try {
          log('    p2Where=' + p2Where + '  clone=' + (p2Follow ? p2Follow : 'none') +
              '  netfollow=' + (p2NetPid === null ? 'off' : p2NetPid) +
              '  placewarm=' + p2NetPlaceWarm + '  arm=' + (p2NetArmAt ? 'pending' : 'done'));
        } catch (eW) { }
        try {
          var bt = Thread.backtrace(det.context, Backtracer.FUZZY);
          var rows = [];
          for (var bi = 0; bi < bt.length && bi < 12; bi++) rows.push('' + bt[bi]);
          if (rows.length) log('    stack: ' + rows.join(' '));
        } catch (eB) { }
      } catch (e) { }
      return false;
    });
  } catch (e) { }
  var U = Process.getModuleByName('user32.dll');
  var GetAsyncKey = new NativeFunction(U.getExportByName('GetAsyncKeyState'), 'int16', ['int']);
  var GetForegroundWindow = new NativeFunction(U.getExportByName('GetForegroundWindow'), 'pointer', []);
  var GetWindowThreadProcessId = new NativeFunction(U.getExportByName('GetWindowThreadProcessId'), 'uint', ['pointer', 'pointer']);
  // ---- Layout-correct key -> character translation. The console used to hardcode US-QWERTY symbol
  // chars per VK, which typed the wrong glyph (e.g. ; -> <) on non-US layouts. Ask Windows instead:
  // ToUnicodeEx(vk, scancode, keyState, ..., HKL) yields exactly what the active layout produces.
  var ToUnicodeEx = new NativeFunction(U.getExportByName('ToUnicodeEx'), 'int', ['uint', 'uint', 'pointer', 'pointer', 'int', 'uint', 'pointer']);
  var MapVirtualKeyW = new NativeFunction(U.getExportByName('MapVirtualKeyW'), 'uint', ['uint', 'uint']);
  var GetKeyboardLayout = new NativeFunction(U.getExportByName('GetKeyboardLayout'), 'pointer', ['uint']);
  var _kbState = Memory.alloc(256), _uniBuf = Memory.alloc(8);
  function curHKL() { try { return GetKeyboardLayout(GetWindowThreadProcessId(GetForegroundWindow(), ptr(0))); } catch (e) { return GetKeyboardLayout(0); } }
  function vkToChar(vk, shift) {
    try {
      for (var i = 0; i < 256; i += 4) _kbState.add(i).writeU32(0);
      if (shift) _kbState.add(0x10).writeU8(0x80);                    // VK_SHIFT down
      var scan = MapVirtualKeyW(vk, 0 /*MAPVK_VK_TO_VSC*/);
      var n = ToUnicodeEx(vk, scan, _kbState, _uniBuf, 4, 4 /*don't mutate kernel state*/, curHKL());
      if (n === 1) { var c = _uniBuf.readU16(); if (c >= 0x20 && c < 0x7f) return String.fromCharCode(c); }
    } catch (e) {}
    return null;
  }
  // Every VK we let the user type in the console: digits+letters, numpad, and OEM punctuation. The
  // actual glyph for each comes from vkToChar (layout-aware), so no per-key char tables to get wrong.
  var TYPE_VKS = [];
  for (var _v = 0x30; _v <= 0x5A; _v++) TYPE_VKS.push(_v);            // 0-9, A-Z
  for (var _v = 0x60; _v <= 0x6F; _v++) TYPE_VKS.push(_v);            // numpad 0-9 * + - . /
  [0x20, 0xBA, 0xBB, 0xBC, 0xBD, 0xBE, 0xBF, 0xC0, 0xDB, 0xDC, 0xDD, 0xDE, 0xE2].forEach(function (v) { TYPE_VKS.push(v); });  // space + OEM
  // True only when OUR game window is the active/foreground one. GetAsyncKeyState is global, so
  // without this the console would keep eating keystrokes while you're typing in another app.
  function gameFocused() {
    try {
      var hwnd = GetForegroundWindow();
      if (hwnd.isNull()) return false;
      var pidBuf = Memory.alloc(4);
      GetWindowThreadProcessId(hwnd, pidBuf);
      return pidBuf.readU32() === Process.id;
    } catch (e) { return true; }
  }

  /* ---------- FOV control (fov <deg>, reset fov) — self-contained Camera::SetFOV hook ---------- */
  var fovRad = null, fovAddr = null, origFovRad = null, fovHooked = false;
  function dcva(a) { var m = Process.findModuleByName('ninja.exe'); return m ? m.base.add(a - 0x400000) : ptr(a); }
  // ---- level warp (load <level>): ChangeLevel()=FUN_00678ba0 loads the scene for m_eUpcomingLevel(0x9DEB20).
  // Scene table is indexed 1=Frontend/menu, 2=C01, 3=C02 ... Fired from the EndScene hook so it works in the
  // menu AND in-game (runs on the game's render thread).
  var ChangeLevelFn = new NativeFunction(dcva(0x678ba0), 'void', []);
  var UPCOMING_LEVEL = dcva(0x9deb20);
  // ---- checkpoint restart (`checkpoint`): the core of the GUI's ZRestartCheckpoint action.
  // FUN_006702a0 reloads the last checkpoint using globals only (no args); it null-checks the saved
  // checkpoint at [0x883d78] first, so it's a safe no-op when none exists (e.g. in the menu).
  var ReloadCheckpointFn = new NativeFunction(dcva(0x6702a0), 'void', []);
  var LEVEL_MAP = { menu:1, frontend:1, c01:2, c02:3, c03:4, c04:6, c06:7, c07:9, c08:11, c09:12, c10:15, c11:16, c12:18, c13:19, c14:21, c15:22 };  // start of each chapter (no C05; sub-areas/bosses omitted)
  var LEVEL_LIST = Object.keys(LEVEL_MAP).sort();
  /* Custom levels are not in LEVEL_MAP -- they are minted on disk and loaded through the
     free scene slot, so the console cannot know their names by itself. The hook process
     scans Scenes/Locations and pushes them here, which is what makes `load ` + Tab list
     your own levels alongside the shipped ones. */
  var CUSTOM_LEVELS = [];      // names, for Tab completion
  var CUSTOM_PATHS = {};       // name (lowercased, alphanumerics only) -> scene path
  var pendingLoad = null;
  var levelCustomStr = null;   // must outlive the call: the engine keeps the pointer
  var solidifiedFor = 0;            // register the baked platform once per level load
  var platformPos = null;           // where bake_platform.py put it; makes the lookup instant
  var platformPrim = 14219;         // the flat slab; `spawn platform <x> <y> <z> [prim]` overrides
  var platformBg = 0, solidWhined = 0;
  var p2Last = null;      // what the last `p2` built, for `p2 attach`
  /* ---------- CAPTURED ANIMATION CLIPS ------------------------------------------------------
     Clips play by Animation::Header POINTER, never by name, and every name guessed through
     ActivatePoseAnim came back null. The engine calls ZLNKOBJ::ActivateAnim (vtable slot 101,
     0x526400) on its own bodies constantly, so the headers are there for the taking -- and a
     capture run showed the player and a 57-bone ZFFActor both animating out of collection
     0x173acd58, the same one `p2 build` lends our body. Header addresses are per-session, so they
     are collected live here rather than written down. `p2 anim` replays the newest. */
  var mpAnimSeen = [], MP_ANIM_MAX = 24;
  try {
    Interceptor.attach(ptr(dcva(0x526400)), { onEnter: function (a) {
      try {
        var self = this.context.ecx, hdr = a[0];
        if (hdr.isNull()) return;
        var bones = self.add(0x18).readU32() >>> 0;
        if (!bones || bones > 256) return;
        var key = '' + hdr;
        for (var i = 0; i < mpAnimSeen.length; i++) if (mpAnimSeen[i].hdr === key) return;
        mpAnimSeen.push({ hdr: key, arg: a[1].toInt32(), bones: bones,
                          coll: self.add(0x88).readU32() >>> 0 });
        if (mpAnimSeen.length > MP_ANIM_MAX) mpAnimSeen.shift();
      } catch (e) { }
    }});
  } catch (e) { log('mp: cannot watch ActivateAnim: ' + e); }

  /* ===== SECOND PLAYER (rebuilt from Tools/docs/subsystems/coop_second_player.md) =====
     The body recipe, in order, every step measured:
         p2 build pr   create the ZLNKOBJ in the PLAYER'S room -- NOT "the main room"; they are
                       different ZROOMs and a geom in the wrong one is never traversed
         p2 bind entity
         p2 dynparent  borrow the player's ZBaseGeomRoomList index  (BEFORE p2 live)
         p2 live       copy a drawn geom's control word (0x40000000 | 0x1000)
         p2 draw       the assigner grants m_lDrawEntryId
         p2 attach fresh  *** the room DRAW-LIST splice -- the step that makes it VISIBLE ***
     Confirmed at the GPU: DrawIndexedPrimitive went 66..66 -> 79..79 per frame (+13 = a body).
     ORDER IS LOAD-BEARING: SetDynamicParent (0x42dd00) int3s once control bit 0x40000000 is set,
     so dynparent must precede live. `p2 dyn` and `p2 ctrl` set that bit early and are harmful.  */
  var p2Follow = null, p2FollowOfs = [150, 0, 0], p2MirrorBusy = false, p2MirrorN = 0;
  var p2MyKeyOf = {};        // header -> [key, frames, fps, dataOff], so a clip is hashed once
  var p2UpdFn = null, p2UpdN = 0;        /* slot 160 UpdateAnimationsAndGroundLink */
  var p2SetFn = null, p2SetM = null, p2SetP = null, p2BlendN = 0;
  var p2ActFn = null, p2LastHdr = 0, p2FBuf = null, p2LastFrame = 0;
  var p2Dir = [0, 0, 1], p2PrevPos = [0, 0, 0];
  /* JUMP HEIGHT. Hiro's jump never moves her ACTOR position -- measured three times, span
     0.00 on X/Y/Z across hundreds of samples while jumping -- it is pure root motion inside
     the clip. Sampling the player's m_pBoneModify block found the pelvis height at
     **+0x2ec**: standing ~59.4, jump peaks ~87-89 (about +30), dipping to ~33 on the crouch
     and landing. The clone's bones carry the same motion (same clip, same skeleton) but
     slot 160's GROUND LINK flattens it, so add the measured rise to the clone's world Y.
     Clamped at >= 0: a crouch must not push the body into the ground. */
  /* ===== JUMP HEIGHT, the real mechanism =====
     Hiro's jump never moves her ACTOR position -- measured three times, span 0.00 on X/Y/Z
     through hundreds of samples. Slot 160 is `UpdateAnimations`**`AndGroundLink`**, and the
     PDB names the subsystem that does it: the clip animates a GROUND BONE and the body's
     transform is composed from m_Ground plus that delta.
     Probing those fields (Tools/groundlink_probe.py) found it outright:
         ZLNKOBJ +0x0f4  = m_QGroundAnimCurrent + 0x18
         standing: EXACTLY 0.00     jump peak: -65.24     (negative going up)
     Because it reads exact zero at rest there is no bob to filter, so the DEADZONE and the
     SCALE FACTOR are both gone -- they existed only to paper over using the pelvis bone as
     a proxy, which levitated while standing and snapped on jumps. This is the arc itself. */
  /* ⚠ READ THE GROUND DELTA MID-FRAME, NOT AT EndScene. m_QGroundAnimCurrent is a per-frame
     delta the update CONSUMES: the probe sampled it asynchronously and saw -65.24 at a jump
     peak, but reading it from the EndScene hook gave exactly 0 every time (`peak jump 0.0`)
     because by end of frame it has already been applied and cleared. The SetBoneFrameBlend
     hook fires on the player every frame while the value is live, so latch it there. */
  /* ===== JUMP HEIGHT: ZFFPlayer +0x628 =====
     Found by sweeping 0x100..0x700 of the player object across repeated jumps. SIXTEEN offsets
     spaced exactly 0xc apart -- 0x628, 0x634, 0x640 ... 0x6f4, i.e. a vec3 ARRAY -- all move in
     perfect lockstep with the identical range: **-57.90 standing, -114.37 at the jump peak**,
     span 56.47. Many points moving in lockstep is the signature of a whole-body vertical offset,
     and the magnitude matches the ~65 the ground-link probe glimpsed.
     So height = baseline - value: exactly 0 standing, about +56 at the peak.

     ⚠ What the jump is NOT, each ruled out by measurement:
       * m_vPos.y -- constant through a jump; it tracks the GROUND you stand on (the author's clue);
       * the pelvis bone (m_pBoneModify +0x2ec, 59.4 -> 89) -- a CONSEQUENCE of the clip, not the
         lift: the clone's pelvis already tracks the player's EXACTLY (59.0/59.0, 80.8/80.8) and
         the clone still does not rise;
       * m_QGroundAnimCurrent+0x18 (+0x0f4) -- reads 0 from every in-frame vantage point tried
         (EndScene, the SetBoneFrameBlend hook, the entry of slot 160), 48 logged frames. */
  /* +0x628 is inside m_CachedColiData (ZFFPlayer +0x60c, 64KB) per the prototype PDB: cached
     collision contacts, which travel ~55 on every jump because the contacts move while airborne.
     That makes it a dependable WITNESS that a jump happened, but it is not the lift and its units
     are not world units -- which is exactly why it gave the clone a real but short arc. The true
     travel is measured at the GPU by `p2 pal`; p2JumpScale carries the ratio between them. */
  var P2_JUMP_OFS = 0x628, p2JumpMax = 0, p2JumpBase = 0;
  /* ===== `p2 pal` -- the player's TRUE vertical travel, read off the skinning palette =====
     Every palette matrix is BoneWorld * InvBind, so translating the whole body shifts every
     matrix's Ty by exactly that much: the TRAVEL of slot 0's Ty is the real lift in world units
     (its absolute value is not a world position, and does not need to be). Hook and layout are
     the ones odd_mod.py proved: SetVertexShaderConstantF, 3 registers per bone, Ty = row1.w. */
  var p2PalOn = 0, p2PalHooked = 0, p2PalN = 0;
  var p2PalLo = 0, p2PalHi = 0, p2PalCLo = 0, p2PalCHi = 0, p2PalPeakC = 0;
  function p2PalInstall() {
    if (p2PalHooked) return true;
    if (!S.dev) return false;
    try {
      var vtP = S.dev.readPointer();
      Interceptor.attach(vtP.add(94 * PS).readPointer(), { onEnter: function (c) {
        try {
          if (!p2PalOn) return;
          /* a skinning palette is a big upload to register 0; smaller ones are other constants */
          if (c[1].toInt32() !== 0 || c[3].toInt32() < 60) return;
          var ty = c[2].add(7 * 4).readFloat();
          if (!(ty === ty) || Math.abs(ty) > 1e9) return;
          var cv = 0;
          try {
            var pbp = p2PlayerBody();
            if (pbp) cv = ptr(pbp).add(P2_JUMP_OFS).readFloat();
          } catch (e2) { }
          if (!p2PalN) {
            p2PalLo = p2PalHi = ty; p2PalCLo = p2PalCHi = cv;
          } else {
            if (ty < p2PalLo) p2PalLo = ty;
            if (ty > p2PalHi) { p2PalHi = ty; p2PalPeakC = cv; }
            if (cv < p2PalCLo) p2PalCLo = cv;
            if (cv > p2PalCHi) p2PalCHi = cv;
          }
          p2PalN++;
        } catch (e) { }
      }});
      p2PalHooked = 1;
      return true;
    } catch (e) { return false; }
  }
  /* `p2 gy` -- STOP GUESSING AT HOOK SITES. Three sample points (EndScene, the
     SetBoneFrameBlend hook, and the entry of slot 160) ALL read exactly 0 from this field,
     while an async 25Hz probe clearly saw -65.24 at a jump peak. So rather than pick a
     fourth site, log the raw value every frame to the file and see WHEN it is non-zero.
     Neighbours are logged too, in case the offset is being misattributed. */
  var p2GyLog = 0, p2GyFrame = 0;
  /* `p2 lift 200` visibly raised the clone, so the geom Y IS the lever and the mechanism is
     right -- the first attempt just applied a peak of 17.1 units, which is imperceptible on
     a body this size. The pelvis rise is real but small in world terms, so scale it.
     Tunable live (`p2 jump <scale>`) rather than guessed, the way the yaw was settled. */
  var p2JumpScale = 1.0;   /* only used by the `coli` source; `bone` needs no scaling */
  /* ===== the jump, from the player's own bone transform =====
     ZLNKOBJ::GetBoneMatPos(float mat[9] out, float pos[3] out, unsigned idx) const -- virtual,
     slot 121, so callable by slot. The mangled name ?GetBoneMatPos@ZLNKOBJ@@UBAXQAM0I@Z gives the
     argument order outright, which is what made this safe to call after an earlier attempt was
     parked for guessing at it. Asking a specific OBJECT for its bone is also what the GPU palette
     hook cannot do: there the player's upload and the clone's are indistinguishable. */
  var p2JumpSrc = 'entry', p2BoneIdx = 0, p2BoneBase = null;
  /* ===== the player's ZRenderEntry: the transform the renderer actually uses =====
       +0x010 m_ObjectToWorldMatrix   two blocks of mat[9]+pos[3]  -> pos.y is +0x38
       +0x0a4 m_pBaseGeom             the back-pointer we identify the entry by
       +0x0a8 m_lPrim                 validated against the geom's own prim
     Measured on the player: +0x34..+0x3c is her exact world position and the Y travels 152.84
     across a jump. Entries are individually allocated -- m_lDrawEntryId is not an array index
     (tested: 1 of 160 indices round-tripped for every plausible stride) -- so the entry is found
     by scanning for the geom pointer ONCE and cached, never per frame. */
  var P2_ENTRY_GEOM = 0xa4, P2_ENTRY_PRIM = 0xa8, P2_ENTRY_Y = 0x38;
  var p2Entry = 0, p2EntryFor = 0, p2EntryBase = null, p2EntryMs = 0;
  /* THE FAST PATH: the engine's own id -> entry pointer table.
       FUN_0046ee30: if (geom->+0x58) return this->+0x34cd8[geom->+0x58];
     `drawThis` is the renderer, captured from the engine's calls during a level load. This is O(1),
     where the scan below cost 22 SECONDS per lookup on the render thread and froze the game. */
  var P2_ENTRY_TABLE = 0x34cd8;
  function p2EntryByDrawId(geom) {
    try {
      if (!geom || !drawThis) return 0;
      var id = ptr(geom).add(0x58).readU16();
      if (!id) return 0;
      var e = tlU32(ptr(drawThis), P2_ENTRY_TABLE + id * 4) >>> 0;
      if (!e) return 0;
      /* validate through the entry's own back-pointer, so a stale or wrong table never passes */
      if ((tlU32(ptr(e), P2_ENTRY_GEOM) >>> 0) !== (geom >>> 0)) return 0;
      return e;
    } catch (e) { return 0; }
  }
  function p2EntryOf(geom) {
    var e = p2EntryByDrawId(geom);
    if (e) { p2EntryMs = 0; return e; }
    return p2EntryFind(geom);              // the slow fallback; see the warning above
  }
  function p2EntryFind(geom) {
    try {
      if (!geom) return 0;
      var prim = tlU32(ptr(geom), 0x68) >>> 0;
      var bytes = [], g = geom >>> 0;
      for (var i = 0; i < 4; i++) {
        bytes.push(('0' + (g & 0xff).toString(16)).slice(-2));
        g = g >>> 8;
      }
      var pat = bytes.join(' ');
      var t0 = Date.now();
      var ranges = Process.enumerateRanges({ protection: 'rw-', coalesce: true });
      for (var r = 0; r < ranges.length; r++) {
        if (ranges[r].size > 0x4000000) continue;          // skip huge reservations
        var hits;
        try { hits = Memory.scanSync(ranges[r].base, ranges[r].size, pat); } catch (e) { continue; }
        for (var h = 0; h < hits.length; h++) {
          var base = hits[h].address.sub(P2_ENTRY_GEOM);
          try {
            var vt = base.readU32() >>> 0;
            /* validate on the ENTRY's own fields, not on the offset alone */
            if ((tlU32(base, P2_ENTRY_PRIM) >>> 0) === prim && vt > 0x400000 && vt < 0x900000) {
              p2EntryMs = Date.now() - t0;
              return base.toUInt32();
            }
          } catch (e2) { }
        }
      }
      p2EntryMs = Date.now() - t0;
    } catch (e) { }
    return 0;
  }
  /* the player's TRUE world position, all three axes, from the render entry. The navmesh node
     does not move for root motion -- not for a jump and not for an attack lunge -- so this is
     what the clone must follow. */
  function p2EntryPos(body) {
    try {
      if (!body) return null;
      var geom = tlU32(ptr(body), 4) >>> 0;
      if (!geom) return null;
      var ent = p2EntryByDrawId(geom);
      if (!ent) {
        if (p2Entry && p2EntryFor === geom &&
            (tlU32(ptr(p2Entry), P2_ENTRY_GEOM) >>> 0) === (geom >>> 0)) ent = p2Entry;
        else return null;
      } else { p2Entry = ent; p2EntryFor = geom; }
      var ep = ptr(ent);
      var x = ep.add(0x34).readFloat(), y = ep.add(0x38).readFloat(),
          z = ep.add(0x3c).readFloat();
      if (!(x === x && y === y && z === z)) return null;
      if (Math.abs(x) > 1e9 || Math.abs(y) > 1e9 || Math.abs(z) > 1e9) return null;
      return [x, y, z];
    } catch (e) { return null; }
  }
  /* the player's rendered ORIENTATION: m_ObjectToWorldMatrix's 3x3 at entry+0x10. Measured as
     [0.677, 0, 0.736 / 0, 1, 0 / 0.736, 0, -0.677] -- a Y rotation with det -1, which is the
     engine's own axis-swap convention, so it can be written straight to SetMatPos. */
  /* SHEATHE / DRAW. Ask the player which bone her sword is on (slot 124) and move the clone's
     sword to match, using the transform the engine itself used for that bone. */
  /* After a draw-entry rebuild the clone's ATTACHED items stop being drawn -- they hang off the
     body's entry -- while the hat survives because it is part of the model variant. So re-attach
     everything the clone owns, with the bone and transform the engine itself used. Re-attaching an
     already-attached geom returns false and does no harm. */
  /* The variant rebuild, done directly and quietly. Going through runCommand('p2 draw') and
     runCommand('p2 attach fresh') printed ~8 overlay lines per rebuild -- each an IPC send -- in a
     single frame, which is the stutter when the hat goes on; and calling the command dispatcher
     from the render tick is what let a rebuild re-enter `p2 go`. */
  function p2QuietRebuild(gp) {
    try {
      if (!drawThis || !drawArg2) return false;
      var ent = new NativeFunction(ptr(dcva(0x46ee30)), 'pointer',
                                   ['pointer', 'pointer', 'pointer'], 'thiscall')(
                  drawThis, gp, drawArg2);
      if (!ent || ent.isNull()) return false;
      /* splice it back into the room's draw list: AttachGeom's worker returns early when the
         geom's room already is this room, so m_pParent is nulled across the call and restored */
      var room = p2PlayerRoom() || p2MainRoom();
      if (room && (tlU32(ptr(room), 0) >>> 0) === 0x777e14) {
        var oldP = tlU32(gp, 0x50) >>> 0;
        gp.add(0x50).writeU32(0);
        try {
          new NativeFunction(ptr(tlU32(ptr(room), 0) >>> 0).add(93 * PS).readPointer(),
                             'void', ['pointer', 'pointer', 'int'], 'thiscall')(
            ptr(room), gp, 1);
        } catch (eA) { }
        if (!(tlU32(gp, 0x50) >>> 0) && oldP) gp.add(0x50).writeU32(oldP);
      }
      return true;
    } catch (e) { return false; }
  }
  /* THE BODIES THIS LEVEL CARRIES. Found offline by walking the PRM's object headers
     (EPrimType 7 at chunk+2) and following each one's part table to its skeleton chunk --
     64-byte bone records with the name at +28. Hiro's skeleton 4765 is 3648/64 = 57 bones,
     matching the bone count the runtime reports, which is what makes the walk trustworthy.
     These five all have Hiro's build (88 x ~119 x ~99 units), and the level's MAT carries
     Suzume, Futo, Ninja01_All, Kunoichi, Sniper and Tora. Nearest bone count first, since the
     clone drives whatever it wears with Hiro's 57-bone skeleton. */
  var P2_BODIES = [
    { id: 4779, bones: 57, parts: 81, who: 'Hiro -- what the player wears' },
    { id: 5205, bones: 56, parts: 57, who: '' },
    { id: 4357, bones: 59, parts: 63, who: '' },
    { id: 5091, bones: 48, parts: 51, who: '' },
    { id: 4991, bones: 66, parts: 93, who: '' }
  ];
  /* Write a geom's prim and force the draw entry to be rebuilt, exactly as the variant work does:
     the prim is only read while the entry's draw data is built, so the write alone changes nothing
     until the entry is dropped and re-granted. Returns what the assigner gave back, so the caller
     can put the old prim back when it gives nothing -- leaving a geom holding a prim the renderer
     cannot resolve faulted it a frame later. */
  /* How many bones the clone's SKELETON drives: ZBoneModifyBase m_lNumActiveBones. The entry's
     bone array is sized from the PRIM instead, so the two can disagree -- and the model must have
     at least as many as the skeleton drives, or the skinning reads past the array. */
  function p2CloneBones() {
    try {
      if (!p2Follow) return 0;
      var bm = tlU32(p2Follow, 0x9c) >>> 0;
      return bm ? (ptr(bm).add(0x10).readU16() >>> 0) : 0;
    } catch (e) { return 0; }
  }
  /* What the renderer allocated for a geom's entry: bone slots and where they live. */
  function p2EntryBones(geom) {
    try {
      var e = p2EntryByDrawId(geom);
      if (!e) return null;
      var ep = ptr(e);
      return { entry: e, bones: tlU32(ep, 0xc4) >>> 0, data: tlU32(ep, 0xb8) >>> 0,
               prim: tlU32(ep, 0xa8) >>> 0 };
    } catch (eB) { return null; }
  }
  /* Take the owned items off the body. An attached geom is placed by the PARENT's bone matrices,
     so anything still attached while the entry's bone block is replaced holds a stale matrix --
     which is the shape of the 0x425263 fault (a matrix read 0x18 past its allocation). */
  /* OUT OF THE WORLD, not just undrawn. ZGEOM::Activate(bool) is virtual slot 20 -- 21 is
     MakeInactive() and 22 MakeActive(), a distinction this file has already paid for once -- and
     slot 20 is the same function (0x4fb1c0) in ZFFActor's, ZLNKOBJ's and ZROOM's tables, so it is
     inherited from ZGEOM and right for a body and for an item duplicate alike. */
  /* p2Last.mA is a NativePointer while p2Own[].geom is a plain number, so normalise rather than
     trusting ptr() to take either. */
  function p2Ptr(v) {
    try {
      if (v === null || v === undefined) return null;
      if (typeof v === 'object' && typeof v.isNull === 'function') return v.isNull() ? null : v;
      var n = (typeof v === 'number') ? (v >>> 0) : (parseInt(v, 10) >>> 0);
      return n ? ptr(n) : null;
    } catch (e) { return null; }
  }
  /* ⚠ NOT used by retirement any more: Activate(false) reported success while the
     body carried on drawing, and the engine calls around it coincided with the
     assert at pc=0x435131. Kept only so the finding is not retried. */
  function p2Deactivate(obj) {
    try {
      var o = p2Ptr(obj);
      if (!o) return false;
      var vt = tlU32(o, 0) >>> 0;
      if (!vt) return false;
      new NativeFunction(ptr(vt).add(20 * PS).readPointer(), 'void',
                         ['pointer', 'int'], 'thiscall')(o, 0);
      return true;
    } catch (e) { return false; }
  }
  /* RETIRE A BODY. Zeroing the geom's draw id is NOT enough: that is only what the assigner
     short-circuits on, while the draw ENTRY stays in the room's list and the renderer keeps
     drawing the body -- frozen, since nothing steps it any more. The author, after cycling the ninjas:
     "the last frame of the past ninja didnt disapear it just keep being there". The duplicates are
     separate geoms with their own entries, so they need it too or the sword and cloth hang in the
     air; they are detached first, because an attached geom is placed by its parent's bone
     matrices. */
  /* STOP A GEOM BEING DRAWN. The inverse of `p2 live`, which makes the clone visible by copying a
     drawn body's control word (0x9038182 -> 0x48019182): a geom the engine really draws carries
     BOTH 0x40000000 and 0x1000, the latter meaning "holds a draw entry". Clearing only 0x1000 --
     which is what retirement used to do -- left 0x40000000 set and the body kept being drawn,
     frozen, since nothing steps it any more. Zeroing the draw id does not help on its own either:
     that is only what the assigner short-circuits on. */
  /* THE ENGINE'S OWN TEARDOWN. The renderer draws from its ENTRY TABLE, not from the geom, which
     is why clearing the geom's control bits left the old ninja standing there. ReleaseDrawEntry at
     0x46e8a0 is the counterpart to the assigner (FUN_0046ee30) -- found by searching for the one
     instruction it must contain, `and dword [esi+0x3c], 0xffffefff`:

         ax  = geom->+0x58                      the draw entry id; returns at once if zero
         ebp = renderer->+0x34cd8[ax]           the entry, from the table p2EntryByDrawId reads
         renderer->+0x34cd8[ax & 0x7fff] = 0    the slot is cleared
         call 0x42c3e0(renderer+0x54cd8, ax-1)  the id goes back on the free list
         geom->+0x3c &= ~0x1000 ; geom->+0x58 = 0
         entry->vtable[0x34](entry)             the entry object is destroyed

     thiscall, ecx = the renderer -- which we hold as `drawThis`, captured from the engine's own
     assigner calls. */
  var p2RelFn = null;
  /* ⚠ OFF. ReleaseDrawEntry works -- it clears the renderer's id-table slot and destroys the entry
     through entry->vtable[0x34] -- and that is precisely the problem: the list the renderer walks
     is a DIFFERENT one, returned by 0x472520, and it still holds the pointer. One frame later:

         0x471845  mov ecx, [edx]                one entry from that list
         0x471847  mov ebp, [ecx + 0xa4]         entry->m_pBaseGeom
         0x47184d  test [ebp + 0x3c], 0x200000   access violation, m_pBaseGeom NULL

     The missing step is removing the geom from the ROOM first (the undo of ZROOM::AttachGeom, slot
     93), and that slot is not identified yet. Until it is, retirement banishes the body instead --
     see p2Banish. Kept here so the finding is not retried. */
  function p2ReleaseEntry(geom) {
    try {
      var gp = p2Ptr(geom);
      if (!gp || !drawThis) return false;
      if (!(gp.add(0x58).readU16())) return false;      // no entry to release
      if (!p2RelFn) {
        p2RelFn = new NativeFunction(ptr(dcva(0x46e8a0)), 'void',
                                     ['pointer', 'pointer', 'int'], 'thiscall');
      }
      p2RelFn(drawThis, gp, 1);
      return true;
    } catch (e) {
      log('p2 release: ReleaseDrawEntry threw ' + e);
      return false;
    }
  }
  /* PUT A RETIRED BODY WHERE IT CANNOT BE SEEN. Nothing steps a retired body any more, so its
     transform never changes again -- which is why the old ninja stands there frozen in its last
     pose. That transform is the render entry's m_ObjectToWorldMatrix position (entry+0x34/38/3c,
     the same words the clone's jump height is read from), so writing it far below the level hides
     the body with no engine call, nothing to assert, and no dead pointer for the renderer to walk.
     The geom's own position goes with it, so anything reading either agrees. */
  var P2_AWAY = -100000.0;
  function p2Banish(geom) {
    var moved = false;
    try {
      var gp = p2Ptr(geom);
      if (!gp) return false;
      var g0 = gp.toUInt32() >>> 0;
      var e = p2EntryByDrawId(g0);
      if (e) {
        var ep = ptr(e);
        ep.add(0x34).writeFloat(0.0);
        ep.add(0x38).writeFloat(P2_AWAY);
        ep.add(0x3c).writeFloat(0.0);
        moved = true;
      }
      gp.add(0x24).writeFloat(0.0);
      gp.add(0x28).writeFloat(P2_AWAY);
      gp.add(0x2c).writeFloat(0.0);
    } catch (e2) { }
    return moved;
  }
  /* Stop a geom being drawn: release its entry (the part that actually matters), then clear the
     control bits `p2 live` sets to make a body visible -- 0x40000000 and 0x1000, the latter meaning
     "holds a draw entry". The bit clearing stays as the fallback for when the renderer is not known
     yet, since it is all we can do without it. */
  /* HIDE A BODY BY MOVING IT, and leave everything else wired. The control bits and the draw-entry
     id used to be cleared here as well, but the move already stops it being seen -- and keeping
     them means a body we may want BACK (p2BodyCache) is still attached to its entry and its items,
     so bringing it back is just a matter of placing it again, which the follow tick does every
     frame. Clearing the draw id would also lose the only handle we have on its entry. */
  function p2Undraw(geom) {
    try {
      var gp = p2Ptr(geom);
      if (!gp) return false;
      return p2Banish(gp) ? 'banished' : 'no entry to move';
    } catch (e) { return false; }
  }
  /* RETIRE A BODY, with NO engine calls. The author saw the previous ninja stay on screen and then a
     crash at pc=0x435131 -- this project's familiar engine assert, the one slot-79 duplication
     used to trigger -- on the swap that had five duplicates rather than four, i.e. the one
     including the HAT, which is part of the model variant and not an attached geom at all.
     Activate(false) was reporting success while the body carried on drawing, so none of those
     calls were earning their risk. Data writes only: the body's geom and every duplicate's geom
     stop drawing, and the duplicates stay attached to the dormant body, which is harmless once
     neither is drawn because nothing reads their matrices. */
  function p2RetireBody(body, geom, own, why) {
    var items = 0;
    try {
      if (own) {
        for (var nm in own) {
          var o = own[nm];
          if (o && o.geom && p2Undraw(o.geom)) items++;
        }
      }
    } catch (e) { }
    var how = p2Undraw(geom);
    log('p2 retire (' + why + '): body ' + (how ? ('undrawn (' + how + ')') : 'NOT undrawn') +
        ', ' + items + ' duplicate(s) undrawn');
    return { body: how ? 1 : 0, items: items };
  }
  function p2DetachOwned(why) {
    var n = 0;
    try {
      if (!p2Follow || !p2Own) return 0;
      if (!p2DetFn) {
        p2DetFn = new NativeFunction(ptr(0x77c124).add(123 * PS).readPointer(),
                                     'void', ['pointer', 'pointer', 'uint'], 'thiscall');
      }
      for (var nm in p2Own) {
        var o = p2Own[nm];
        if (!o || !o.geom) continue;
        try { p2DetFn(p2Follow, ptr(o.geom), o.bone >>> 0); n++; } catch (e1) { }
      }
      if (n) log('p2 detach: ' + n + ' item(s) taken off before ' + why);
    } catch (e) { }
    return n;
  }
  /* AN ENTITY'S NAME. The engine's own character test reads it at geom+0x6c and wildcard-matches
     it ("*Futo_01"); 0x4fa200 falls back to a static string when the field is null, so a null is
     "unnamed", not an error. Everything here is read-only and guarded -- the walk hands us raw
     candidate pointers. */
  function p2GeomName(bg) {
    try {
      var p = worldU32(bg, 0x6c) >>> 0;
      if (p < 0x10000) return null;
      var s = ptr(p).readCString();
      if (!s || !s.length || s.length > 48) return null;
      if (!/^[A-Za-z0-9_#.\- ]+$/.test(s)) return null;
      return s;
    } catch (e) { return null; }
  }
  /* What `p2 ninjas` found: character name -> its body, and weapon name -> its item. */
  var p2Ninjas = {}, p2NinjaItems = {};
  /* The dormant enemies this level ships. primid 3005 is Samurai_Small (the skinned mesh an
     Enemy_Samurai_Small_01 actor named "Ground" carries) and 4077 turned up beside it in the
     test-level survey; `samurai prims` lists what else is dormant and `samurai prim <id>` adds
     one. samWoke remembers what we switched on so `samurai off` can put it back. */
  var SAM_PRIMS = [3005, 4077], samWoke = [];
  /* SPLICE A GEOM INTO THE ROOM'S DRAW LIST -- what `p2 attach fresh` does, for any geom rather
     than only p2Last's. This is the step the woken samurai were missing: the assigner granted them
     entries (draw=34..37) and the renderer handed the very same entry pointer to the clone moments
     later, which is what happens to a geom that is never spliced in -- its entry is recycled
     straight back.

     The two load-bearing details, both from `p2 attach fresh`:
       * THE MAIN ROOM, not the player's. Attaching to the main room gives link 0x2824 and a parent
         set by the call; the player's room gives a self-referential 0x2a992a99 -- a list of one --
         and the geom stays invisible.
       * m_pParent (+0x50) is NULLED across the call, because the worker returns early when the
         geom's room already IS this room, and within it +0x50 is read exactly once and never
         dereferenced. Nulling it lets the whole body run, draw-list splice included. */
  function p2AttachToRoom(geom) {
    try {
      var gp = p2Ptr(geom);
      if (!gp) return null;
      var room = p2MainRoom();
      if (!room || (tlU32(ptr(room), 0) >>> 0) !== 0x777e14) return null;
      var oldP = tlU32(gp, 0x50) >>> 0;
      gp.add(0x50).writeU32(0);
      try {
        new NativeFunction(ptr(tlU32(ptr(room), 0) >>> 0).add(93 * 4).readPointer(),
                           'void', ['pointer', 'pointer', 'int'], 'thiscall')(ptr(room), gp, 1);
      } catch (eA) { }
      var nowP = tlU32(gp, 0x50) >>> 0;
      if (!nowP && oldP) gp.add(0x50).writeU32(oldP);
      return { parent: tlU32(gp, 0x50) >>> 0, draw: gp.add(0x58).readU16(),
               dyn: gp.add(0x5a).readU16(), link: tlU32(gp, 0x5c) >>> 0 };
    } catch (e) { return null; }
  }
  function p2PrimSwap(gp, prim, why) {
    var was = 0;
    try { was = gp.add(0x58).readU16(); } catch (e) { }
    var g0 = gp.toUInt32() >>> 0;
    var before = p2EntryBones(g0);
    var off = p2DetachOwned(why);
    p2VarGrace = 6;           // a fresh entry reads garbage for a frame or two
    p2SmPos = null;
    /* THE OLD VERSION'S REDRESS. Rebuilding the draw entry gives the entry the new prim but never
       makes the engine rebind the MESH -- measured: entry bones went 57 -> 59 -> 66 while the model
       on screen never changed. __mpRedress recorded the way round it long ago: hide the body, write
       the prim while nothing is drawing it, show it again. Slot 20 is Activate(bool), inherited
       from ZGEOM by this class (0x4fb1c0 in both tables). */
    var acted = false;
    try {
      var vtS = tlU32(p2Follow, 0) >>> 0;
      if (vtS) {
        var actS = new NativeFunction(ptr(vtS).add(20 * PS).readPointer(), 'void',
                                      ['pointer', 'int'], 'thiscall');
        actS(p2Follow, 0);                    // out of the world
        gp.add(0x68).writeU32(prim >>> 0);    // ... change the mesh ...
        actS(p2Follow, 1);                    // ... and back in
        acted = true;
      }
    } catch (eR) { log(why + ': Activate threw ' + eR); }
    if (!acted) gp.add(0x68).writeU32(prim >>> 0);
    var entry = 0;
    try { entry = gp.add(0x58).readU16(); } catch (e) { }
    /* Only rebuild by hand if Activate did NOT leave the geom with a draw entry. Doing both risks
       inserting the geom into the room's draw list twice, which this file warns is a worse bug
       than anything it would fix. */
    var rebuilt = false;
    if (!entry) {
      gp.add(0x58).writeU16(0);
      var ct = tlU32(gp, 0x3c) >>> 0;
      if (ct & 0x1000) gp.add(0x3c).writeU32((ct & ~0x1000) >>> 0);
      runCommand('p2 draw');
      runCommand('p2 attach fresh');
      rebuilt = true;
      try { entry = gp.add(0x58).readU16(); } catch (e) { }
    }
    var items = p2ReattachOwned(why);
    var after = p2EntryBones(g0);
    var skel = p2CloneBones();
    log(why + ': prim ' + prim + ', entry ' + was + ' -> ' + entry +
        (acted ? ' via Activate' : '') + (rebuilt ? ' + hand rebuild' : '') +
        ', items ' + off + ' off / ' + items + ' back' +
        ', skeleton drives ' + skel + ' bone(s)' +
        ', entry bones ' + (before ? before.bones : '?') + ' -> ' + (after ? after.bones : '?') +
        ', entryPrim ' + (before ? before.prim : '?') + ' -> ' + (after ? after.prim : '?') +
        ', boneData 0x' + (before ? before.data.toString(16) : '?') + ' -> 0x' +
        (after ? after.data.toString(16) : '?'));
    return { was: was, entry: entry, items: items, off: off, skel: skel, acted: acted,
             rebuilt: rebuilt, entryPrim: after ? after.prim : 0,
             bonesBefore: before ? before.bones : 0, bonesAfter: after ? after.bones : 0 };
  }
  function p2ReattachOwned(why) {
    try {
      if (!p2Follow || !p2Own) return 0;
      var vt = tlU32(p2Follow, 0) >>> 0;
      if (!vt) return 0;
      var att = new NativeFunction(ptr(vt).add(122 * PS).readPointer(), 'bool',
                                   ['pointer', 'pointer', 'uint', 'pointer', 'pointer'],
                                   'thiscall');
      if (!p2GiveMat) {
        p2GiveMat = Memory.alloc(36); p2GivePos = Memory.alloc(12);
        p2Keep.push(p2GiveMat, p2GivePos);
      }
      var n = 0;
      for (var nm in p2Own) {
        var o = p2Own[nm];
        if (!o || !o.geom) continue;
        var rec = (p2ByBone[nm] && p2ByBone[nm][o.bone >>> 0]) || null;
        for (var m = 0; m < 9; m++) {
          p2GiveMat.add(m * 4).writeFloat(rec && rec.mat.length === 9 ? rec.mat[m]
                                          : (m % 4 === 0 ? 1.0 : 0.0));
        }
        for (var v = 0; v < 3; v++) {
          p2GivePos.add(v * 4).writeFloat(rec ? rec.pos[v] : 0.0);
        }
        try { if (att(p2Follow, ptr(o.geom), o.bone >>> 0, p2GiveMat, p2GivePos)) n++; }
        catch (e1) { }
      }
      if (n) log('p2 reattach: ' + n + ' item(s) re-attached after ' + why);
      return n;
    } catch (e) { return 0; }
  }
  function p2SheathTick() {
    try {
      p2Where = 'sheath';
      /* ⚠ NOT ON A NET-DRIVEN CLONE, NOR ON A SETTLING ONE. This re-attaches the clone's sword
         (slot 123 detach, slot 122 attach) whenever the LOCAL player's sword changes bone, and
         0x45e00a -- the assert that killed a copy twice -- walks an attach table. The second time
         netfollow was still OFF with the takeover pending, i.e. the body was 175ms old: a fresh
         body is as fragile as a net-driven one, and the local sword says nothing about the peer
         either way. */
      if (p2NetPid !== null || p2NetArmAt || p2NetPlaceWarm > 0 || p2VarGrace > 0) {
        p2Where = 'idle';
        return;
      }
      if (!p2SheathOn || !p2Follow || !p2Own || !p2PlayerSword) { p2Where = 'idle'; return; }
      var own = p2Own['Sword_Hiro_01'];
      if (!own || !own.geom) return;
      var pb = p2PlayerBody();
      if (!pb) return;
      if (!p2BoneIdFn) {
        p2BoneIdFn = new NativeFunction(ptr(0x77c124).add(124 * PS).readPointer(),
                                        'uint', ['pointer', 'pointer'], 'thiscall');
      }
      var bone = p2BoneIdFn(ptr(pb), ptr(p2PlayerSword)) >>> 0;
      /* only act on the two bones the engine actually uses, so a stray read cannot fling the
         sword onto some random bone */
      if (bone !== 31 && bone !== 34) return;
      if (bone === (own.bone >>> 0)) return;
      var rec = p2ByBone['Sword_Hiro_01'] && p2ByBone['Sword_Hiro_01'][bone];
      if (!rec) return;
      if (!p2DetFn) {
        p2DetFn = new NativeFunction(ptr(0x77c124).add(123 * PS).readPointer(),
                                     'void', ['pointer', 'pointer', 'uint'], 'thiscall');
      }
      if (!p2GiveMat) {
        p2GiveMat = Memory.alloc(36); p2GivePos = Memory.alloc(12);
        p2Keep.push(p2GiveMat, p2GivePos);
      }
      var attF = new NativeFunction(ptr(tlU32(p2Follow, 0) >>> 0).add(122 * PS).readPointer(),
                                    'bool', ['pointer', 'pointer', 'uint', 'pointer', 'pointer'],
                                    'thiscall');
      p2DetFn(p2Follow, ptr(own.geom), own.bone >>> 0);
      for (var m = 0; m < 9; m++) {
        p2GiveMat.add(m * 4).writeFloat(rec.mat.length === 9 ? rec.mat[m]
                                        : (m % 4 === 0 ? 1.0 : 0.0));
      }
      for (var v = 0; v < 3; v++) p2GivePos.add(v * 4).writeFloat(rec.pos[v]);
      attF(p2Follow, ptr(own.geom), bone, p2GiveMat, p2GivePos);
      own.bone = bone;
      p2SheathN++;
      p2Where = 'idle';          // the label must not outlive the call that set it
      log('p2 sheath: sword -> bone ' + bone + (bone === 31 ? ' (hand)' : ' (sheathed)'));
    } catch (e) { }
  }
  function p2EntryMat(body) {
    try {
      if (!body) return null;
      var geom = tlU32(ptr(body), 4) >>> 0;
      if (!geom) return null;
      var ent = p2EntryByDrawId(geom);
      if (!ent) return null;
      var out = [], ep = ptr(ent);
      for (var i = 0; i < 9; i++) {
        var v = ep.add(0x10 + i * 4).readFloat();
        if (!(v === v) || Math.abs(v) > 4.0) return null;      // a rotation element is bounded
        out.push(v);
      }
      /* reject an all-zero matrix: a fresh entry can read zeros for a frame */
      var mag = 0;
      for (var k = 0; k < 9; k++) mag += Math.abs(out[k]);
      if (mag < 0.5) return null;
      return out;
    } catch (e) { return null; }
  }
  function p2EntryY(body) {
    try {
      if (!body) return null;
      var geom = tlU32(ptr(body), 4) >>> 0;
      if (!geom) return null;
      /* RESOLVE EVERY FRAME. The draw entry is re-granted -- `p2 follow` saw 0x2e180018 while
         moments later the player's entry was 0x1d18b000 -- so a cached pointer goes stale and the
         jump silently reads a dead struct. That was the regression. The id-table lookup is a
         couple of reads, so there is nothing to save by caching. */
      var ent = p2EntryByDrawId(geom);
      if (!ent) {
        /* fall back to the cached scan result, but only while it still belongs to this geom */
        if (p2Entry && p2EntryFor === geom &&
            (tlU32(ptr(p2Entry), P2_ENTRY_GEOM) >>> 0) === (geom >>> 0)) {
          ent = p2Entry;
        } else {
          return null;
        }
      } else {
        p2Entry = ent; p2EntryFor = geom;
      }
      var y = ptr(ent).add(P2_ENTRY_Y).readFloat();
      return (y === y && Math.abs(y) < 1e9) ? y : null;
    } catch (e) { return null; }
  }
  var p2BoneMat = null, p2BonePos = null, p2BoneFns = {};
  function p2BoneAt(obj, idx) {
    try {
      if (!obj) return null;
      if (!p2BoneMat) {
        p2BoneMat = Memory.alloc(36); p2BonePos = Memory.alloc(12);
        p2Keep.push(p2BoneMat, p2BonePos);
      }
      /* through the OBJECT's own vtable: the player is a ZFFPlayer and the clone a ZLNKOBJ, so
         they share the slot but not the vtable address */
      var vt = tlU32(ptr(obj), 0) >>> 0;
      if (!vt) return null;
      var key = '' + vt;
      var fn = p2BoneFns[key];
      if (!fn) {
        fn = new NativeFunction(ptr(vt).add(121 * PS).readPointer(), 'void',
                                ['pointer', 'pointer', 'pointer', 'uint'], 'thiscall');
        p2BoneFns[key] = fn;
      }
      p2BonePos.writeFloat(0);
      fn(ptr(obj), p2BoneMat, p2BonePos, idx >>> 0);
      var y = p2BonePos.add(4).readFloat();
      return (y === y && Math.abs(y) < 1e9) ? y : null;
    } catch (e) { return null; }
  }
  /* the orientation answer, dialled in live: the engine's base matrix is the anti-diagonal
     [0 0 1 / 0 1 0 / 1 0 0] whose determinant is -1 -- a MIRROR -- so a clean rotation (det +1)
     inverts the triangle winding and the body renders INSIDE-OUT, which looks exactly like a
     half-transparent character. Carrying the same axis swap fixes it. */
  var p2Swap = true, p2YawFlip = false, p2YawOff = 180;
  /* facing gate: below p2FaceMin the delta is noise; a near-reversal needs a step of
     at least p2FaceTrust to be believed. `p2 face <min> <trust>` tunes it live. */
  var p2FaceMin = 2.0, p2FaceTrust = 8.0, p2FaceRej = 0;
  var p2FaceSrc = 'entry', p2FaceEntryOk = 0, p2FaceEntryMiss = 0;
  var p2EntryXZ = true;
  function p2Nums(c) {
    /* skip the command words: matching the first number in the raw string picks up the "2" in
       "p2", which silently made `p2 yaw 90` mean 2 degrees */
    var t = String(c).toLowerCase();
    var i = t.indexOf(' ');
    if (i >= 0) { i = t.indexOf(' ', i + 1); }
    var tail = i >= 0 ? String(c).substring(i) : '';
    return (tail.match(/-?[0-9]+(\.[0-9]+)?/g) || []).map(parseFloat);
  }
  function p2Sub(cmd, word) {
    return String(cmd).toLowerCase().indexOf('p2 ' + word) === 0;
  }
  function p2Has(cmd, word) {
    return String(cmd).toLowerCase().indexOf(' ' + word) >= 0;
  }
  function p2PlayerBody() {
    try {
      var g = tlU32(0x86382c, 0) >>> 0;
      return g ? (tlU32(ptr(g), 0xa2c) >>> 0) : 0;
    } catch (e) { return 0; }
  }
  function p2MainRoom() {
    try {
      var g = tlU32(0x863810, 0) >>> 0, p = g ? tlU32(ptr(g), 0xa8) >>> 0 : 0;
      return p ? (tlU32(ptr(p), 0x98) >>> 0) : 0;
    } catch (e) { return 0; }
  }
  function p2PlayerRoom() {
    /* the player's room comes out of its geom's m_iDynamicParentNr: that is an index into the
       ZBaseGeomRoomList table at [[0x883ff8]+0x2c], stride 28, whose element [0] is the ZROOM */
    try {
      var mgr = tlU32(0x883ff8, 0) >>> 0;
      var base = mgr ? tlU32(ptr(mgr), 0x2c) >>> 0 : 0;
      var pb = p2PlayerBody();
      var pg = pb ? tlU32(ptr(pb), 4) >>> 0 : 0;
      var idx = pg ? ptr(pg).add(0x5a).readU16() : 0;
      if (!base || !idx) return 0;
      var r = tlU32(ptr((base + (idx - 1) * 28) >>> 0), 0) >>> 0;
      return (r && (tlU32(ptr(r), 0) >>> 0) === 0x777e14) ? r : 0;
    } catch (e) { return 0; }
  }

  /* ===== THE ANIMATION MIRROR =====
     Diffing standing against running on the player's body showed that during ordinary play the
     player receives NO ActivateAnim/segment calls at all -- only
         SetBoneFrameBlend(Animation::Header* clip, float frame)   slot 104, 0x525400
     called every frame with an advancing frame value. So that hook is a per-frame READOUT of
     which clip the player is in. We start that clip on our body through slot 101 (ActivateAnim),
     the only entry proven safe on it, and let slot 160 advance it.
     ⚠ NEVER call slot 100 or slot 104 on our body -- both crash the game natively; 104 sets the
     frame of an ALREADY ACTIVE clip.
     ⚠ Re-trigger on the frame WRAP as well as a header change: the clip is a one-shot, so without
     that the body animates for a few seconds and freezes. */
  try {
    Interceptor.attach(ptr(dcva(0x525400)), { onEnter: function (a) {
      try {
        if (!p2Follow || p2MirrorBusy) return;
        var self = this.context.ecx, hdr = a[0];
        if (!hdr || hdr.isNull()) return;
        var pb = p2PlayerBody();
        if (!pb || self.toUInt32() !== pb) return;
        var hk = hdr.toUInt32() >>> 0;
        if (!p2FBuf) p2FBuf = Memory.alloc(4);
        p2FBuf.writeU32(a[1].toUInt32() >>> 0);
        var f = p2FBuf.readFloat();
        /* ===== WHAT WE SEND: this clip, by the numbers the file defines ===== */
        if (p2NetAnimOn) {
          p2MyClipA = hk;
          p2MyFrame = (f === f && f >= 0 && f <= 1) ? f : 0;
          if (p2SeenA[hk] === undefined) {
            try {
              var collS = tlU32(ptr(pb), 0x88) >>> 0;
              p2SeenA[hk] = collS;
              if (p2SeenNA++ < 4096) p2KeyNoteA(hdr);
              p2MyKey = p2ClipKeyA(hdr);
              p2MyCf = hdr.add(2).readU16();
              p2MyCr = hdr.add(4).readU16();
              p2MyCo = tlU32(hdr, 0xc) >>> 0;
              /* and its INDEX in the directory: the arrays are laid out identically in both copies
                 (measured -- the same clip sat at the same offset, 0x50-aligned), so this travels,
                 and the receiver validates it against the frames and fps before using it */
              p2MyCi = (p2AnchorAddr && ((hk - p2AnchorAddr) % 0x50) === 0)
                       ? (((hk - p2AnchorAddr) / 0x50) | 0) : -32768;
              p2MyKeyOf[hk] = [p2MyKey, p2MyCf, p2MyCr, p2MyCo, p2MyCi];
            } catch (eS) { }
          } else {
            var rec = p2MyKeyOf[hk];           // cached: no hashing on a clip we have sent before
            if (rec) {
              p2MyKey = rec[0]; p2MyCf = rec[1]; p2MyCr = rec[2]; p2MyCo = rec[3];
              p2MyCi = (rec[4] === undefined) ? -1 : rec[4];
            }
          }
        }
        /* ⚠ THE LOCAL MIRROR NEVER ANIMATES A SESSION'S BODY. In netfollow mode it would fight
           their clips, and for an OWNED body it is simply wrong: if their clip cannot be resolved
           the body keeps what it has rather than impersonating this player. */
        if (p2NetOwned) return;
        if (p2NetAnimOn && p2NetPid !== null) return;
        var fresh = (hk !== p2LastHdr) || (f < p2LastFrame - 0.01);
        if (p2TraceN > 0) {
          p2TraceN--;
          log('p2 anim: hdr 0x' + hk.toString(16) + ' frame ' + f.toFixed(2) +
              ' prev ' + p2LastFrame.toFixed(2) +
              (hk !== p2LastHdr ? '  HEADER-CHANGED' : '') +
              (f < p2LastFrame - 0.01 ? '  WRAPPED' : '') +
              (fresh ? '  -> activate' : '  (held)'));
        }
        p2LastFrame = f;
        /* sample the clone's ActiveAnimation against the player's normalised frame, to find which
           field carries the phase (`p2 animfields`) */
        if (p2AFN > 0 && p2ActObj) {
          p2AFN--;
          try {
            p2AFPlayer.push(f);
            for (var ao = 0; ao < p2AFSpan; ao += 4) {
              var av = ptr(p2ActObj).add(ao).readFloat();
              if (!(av === av) || Math.abs(av) > 1e9) continue;
              if (p2AFLo[ao] === undefined) { p2AFLo[ao] = av; p2AFHi[ao] = av; }
              else {
                if (av < p2AFLo[ao]) p2AFLo[ao] = av;
                if (av > p2AFHi[ao]) p2AFHi[ao] = av;
              }
            }
          } catch (eAF) { }
        }
        /* PHASE: give the clone the player's current frame. Only when the clone already holds
           this exact clip (slot 101 activated it), which is the "already active" condition the
           standing note describes for slot 104. */
        if (p2SyncOn && p2Follow && !p2MirrorBusy && hk === p2LastHdr) {
          try {
            if (!p2SyncFn) {
              p2SyncFn = new NativeFunction(ptr(0x77c124).add(104 * PS).readPointer(),
                                            'void', ['pointer', 'pointer', 'float'], 'thiscall');
            }
            p2MirrorBusy = true;
            try { p2SyncFn(p2Follow, hdr, f); p2SyncN++; }
            finally { p2MirrorBusy = false; }
          } catch (eS) { p2SyncErr++; p2MirrorBusy = false; }
        }
        if (!fresh) return;
        p2MirrorBusy = true;
        try {
          if (!p2ActFn) {
            p2ActFn = new NativeFunction(ptr(0x77c124).add(101 * 4).readPointer(),
                                         'pointer', ['pointer', 'pointer', 'int'], 'thiscall');
          }
          var actRet = p2ActFn(p2Follow, hdr, 3);
          /* keep it: this object is the clone's live clip, and the phase field we need is in it */
          try { if (actRet && !actRet.isNull()) p2ActObj = actRet.toUInt32() >>> 0; } catch (eA4) { }
          if (p2TraceN > 0) {
            log('p2 anim:   ActivateAnim(hdr 0x' + hk.toString(16) + ') -> ' +
                (actRet && !actRet.isNull() ? actRet : 'NULL'));
          }
          p2LastHdr = hk;
          p2BlendN++;
        } finally { p2MirrorBusy = false; }
      } catch (e) { p2MirrorBusy = false; }
    }});
  } catch (e) { log('p2: cannot watch SetBoneFrameBlend: ' + e); }
  /* WHAT DRIVES AN ATTACK. `p2 animtrace` proved the clips that arrive through
     SetBoneFrameBlend all mirror correctly, and that there is a multi-second GAP with no calls at
     all exactly where the swings happen -- so an attack is driven elsewhere and the clone simply
     holds its last pose. These are the PDB's other animation entry points on ZLNKOBJ; "segment"
     is what an attack chain would be.
     ⚠ slots 100 and 104 must never be CALLED on our body (both crash it natively); hooking the
     player's to watch is a different thing and is safe. */
  try {
    var animSlots = [[99, 'ActivateAnimSegment'], [100, 'ActivateAnimSegment2'],
                     [101, 'ActivateAnim'], [102, 'SetActiveAnimDestination'],
                     [107, 'ActivatePoseAnim']];
    var animSeen = {};
    for (var ai = 0; ai < animSlots.length; ai++) {
      (function (slot, nameA) {
        try {
          var fnA = ptr(0x77c124).add(slot * 4).readPointer();
          if (animSeen[fnA.toString()]) return;
          animSeen[fnA.toString()] = 1;
          Interceptor.attach(fnA, { onEnter: function (a) {
            try {
              var self = this.context.ecx.toUInt32() >>> 0;
              var isMe = (self === (p2PlayerBody() >>> 0));
              var who = isMe ? 'PLAYER'
                        : (p2Follow && self === (p2Follow.toUInt32() >>> 0)) ? 'clone' : 'other';
              if (who === 'other') return;
              if (p2TraceN > 0) {
                p2TraceN--;
                log('p2 anim: ' + who + ' slot ' + slot + ' ' + nameA +
                    '  a0=' + a[0] + ' a1=' + a[1] + ' a2=' + a[2]);
              }
              /* ===== MIRROR THE ATTACK =====
                 Slot 100 is how an attack reaches the player: measured, 11 calls across a few
                 swings, while SetBoneFrameBlend went silent for 4.2s in the same window. a0 is
                 an Animation::Header* (same heap region as the clip headers that arrive on
                 SetBoneFrameBlend), so it can go through the activation path already proven on
                 our body rather than a new one. */
              /* MY ATTACK, for the other copy: attacks arrive through slot 100 and never
                 through the per-frame blend, so they travel as their own key plus a counter. */
              if (isMe && slot === 100 && p2NetAnimOn) {
                try {
                  var hA = a[0];
                  if (hA && !hA.isNull()) {
                    p2MySeg = hA.toUInt32() >>> 0;
                    p2MySegSeq++;
                    p2MySegKey = p2ClipKeyA(hA);
                    p2MySf = hA.add(2).readU16();
                    p2MySr = hA.add(4).readU16();
                    p2MySo = tlU32(hA, 0xc) >>> 0;
                    p2MySi = (p2AnchorAddr && ((p2MySeg - p2AnchorAddr) % 0x50) === 0)
                             ? (((p2MySeg - p2AnchorAddr) / 0x50) | 0) : -32768;
                    if (p2SeenA[p2MySeg] === undefined) {
                      var pbA2 = p2PlayerBody();
                      p2SeenA[p2MySeg] = pbA2 ? (tlU32(ptr(pbA2), 0x88) >>> 0) : 1;
                      p2KeyNoteA(hA);
                    }
                  }
                } catch (eA) { }
              }
              if (isMe && slot === 100 && p2SegMode !== 'off' && p2Follow && !p2MirrorBusy &&
                  !(p2NetAnimOn && p2NetPid !== null)) {
                var hdrS = a[0];
                if (hdrS && !hdrS.isNull()) {
                  p2MirrorBusy = true;
                  try {
                    if (p2SegMode === 'seg') {
                      /* replay slot 100 verbatim with the engine's own arguments. Exact, but the
                         standing note is that slot 100 crashes our body -- opt-in only. */
                      if (!p2SegFn) {
                        p2SegFn = new NativeFunction(ptr(0x77c124).add(100 * 4).readPointer(),
                                                     'pointer',
                                                     ['pointer', 'pointer', 'int', 'int'],
                                                     'thiscall');
                      }
                      p2SegFn(p2Follow, hdrS, a[1].toInt32(), a[2].toInt32());
                    } else {
                      if (!p2ActFn) {
                        p2ActFn = new NativeFunction(ptr(0x77c124).add(101 * 4).readPointer(),
                                                     'pointer', ['pointer', 'pointer', 'int'],
                                                     'thiscall');
                      }
                      p2ActFn(p2Follow, hdrS, 3);
                    }
                    p2SegN++;
                    /* so the SetBoneFrameBlend mirror does not immediately fight this: the
                       attack's own header becomes the one we consider current */
                    p2LastHdr = hdrS.toUInt32() >>> 0;
                  } finally { p2MirrorBusy = false; }
                }
              }
            } catch (e2) { p2MirrorBusy = false; }
          }});
        } catch (e1) { }
      })(animSlots[ai][0], animSlots[ai][1]);
    }
  } catch (e) { log('p2: cannot watch the anim entry points: ' + e); }
  /* ===== capture the engine attaching items to bones =====
     slot 122, ZLNKOBJ::AttachBaseGeomToBone(const ZBaseGeom*, unsigned boneId,
     const float mat[9], const float pos[3]) -> bool, at 0x527410 (ZFFPlayer's vtable shares the
     same function, so this one hook covers the player too).
     It takes a geom POINTER, which is the whole point: the attach TABLE on the character
     (ZBoneModifyBase +0x14, ZStackArray<12, ZAttachGeom>) stores handles instead, and resolving
     those would mean reversing g_apPrimHandleToPointerTable.
     Hooked HERE, at agent load, because an external hook caught nothing in 25s of drawing and
     sheathing the sword: items are attached once per LEVEL LOAD. */
  var p2Attaches = [], p2MyAttaches = [], p2HatAttaches = [], p2AttachN = 0, p2HatLogN = 0;
  var p2TraceN = 0;
  /* attacks arrive as anim SEGMENTS (slot 100), not through SetBoneFrameBlend */
  var p2SegMode = 'act', p2SegN = 0, p2SegFn = null;
  /* phase sync: drive the clone's clip frame from the player's, so one-shots (the
     hat put-on, where the hat travels hand -> head) line up instead of the clone
     starting the clip from the beginning. Opt-in: slot 104 is on the list of calls
     reported to crash a hand-built body. */
  /* ⚠ CONFIRMED BY CRASH: slot 104 kills a hand-built body even with the engine's own
     header and frame. `p2 sync` is left in place only so the finding is not retried;
     DO NOT turn it on. Phase has to come from the ActiveAnimation object instead. */
  var p2SyncOn = false, p2SyncFn = null, p2SyncN = 0, p2SyncErr = 0;
  /* the ActiveAnimation* slot 101 hands back for the clone, and a sampler to find the
     field that carries the clip's phase */
  var p2ActObj = 0, p2AFN = 0, p2AFSpan = 0x60, p2AFLo = {}, p2AFHi = {}, p2AFPlayer = [];
  var p2GiveMat = null, p2GivePos = null, p2Own = null;
  /* per-item, per-bone attach transforms, and the player's own sword geom: the
     sheathe/draw mirror needs both of the sword's bones, not just the current one */
  var p2ByBone = {}, p2PlayerSword = 0;
  var p2SheathOn = true, p2SheathN = 0, p2BoneIdFn = null, p2DetFn = null;
  var p2JitN = 0, p2JitFrame = 0, p2JitStride = 1, p2EntryWrite = false;
  var p2HatWatchN = 0, p2HatGeom = 0, p2HatLast = '', p2HatSlot = 0;
  /* ===== `p2 parts` -- which model parts get drawn, and how many times =====
     The hat is a SKINNED PART of Hiro's model (Mod Studio: chunks 10517 dome / 10633 brim, stride
     52, no attach bone), not a rigid prop on a bone like the sword (chunk 307, stride 40, bone).
     So it is drawn with the character's palette, and both bodies share the model -- a part drawn
     for both appears twice a frame under one (nv, pc) signature, a player-only part once. */
  var p2PartsOn = 0, p2PartsHooked = 0, p2PartsFrames = 0, p2PartsCur = {}, p2PartsTot = {};
  /* entry+0x80: the third word of m_RenderEntryInstanceTable. Player 0xd8, clone 0x48 --
     two extra bits (0x80, 0x10) against exactly two missing draws (the hat's dome and
     brim). Copied per frame because the draw entry is re-granted. */
  var P2_INST_MASK = 0x80, p2HatBits = false, p2HatBitsWas = -1, p2HatBitsN = 0;
  /* the hat's two draws, from `p2 parts`: only the player emits them */
  var p2CallerN = 0, p2CallerHooked = 0, p2CallerSeen = {}, p2CallerWant = [36, 32];
  /* 0x48f290 = the engine's own __thiscall wrapper around DrawIndexedPrimitive
     (forwards to device vtable +0x148). Hooking it gives the PER-PART caller. */
  var p2Caller2N = 0, p2Caller2Hooked = 0, p2Caller2Seen = {};
  /* the variant selects which parts of the model draw: SPrimObject +0x0f lVariantId,
     ZRenderEntry +0x06, ZLNKOBJ +0x4c. Player = 2 with the hat on, clone = 1. */
  var p2VariantKeep = -1, p2VariantN = 0;
  /* the clone's hat follows the player's: variant 2 = with hat, 1 = without */
  /* ⚠ PINNED, NOT MIRRORED, and that is a deliberate trade the author chose after seeing both.
     Following the player's variant costs ONE DRAW-ENTRY REBUILD PER HAT TOGGLE, and that
     rebuild is a visible hitch (the engine regenerates draw data; 16 of them in one test).
     It also cannot look right: the clone starts every clip at frame 0, so the hat pops
     onto its head instead of travelling from its hand, and the engine's own frame setter
     (slot 104) is CONFIRMED to crash a hand-built body. Pinning the clone to variant 2
     means it always wears the hat: one rebuild at build time, no hitch, nothing to pop.
     `p2 varauto` turns mirroring back on. */
  var p2VarAuto = true, p2VarPending = false, p2VarCool = 0, p2VarSwaps = 0;
  /* WHICH NINJA THE PLAYER HAS SELECTED. No hook on the wheel: every character change
     ends with the player's geom wearing a different PrimId, whichever way it was made,
     so the clone watches that one word. Acting on it means REBUILDING the clone, not
     writing the prim live -- a prim written to a geom already being drawn does not
     rebind (multiplayer_character_visuals.md), while `p2 build` dresses the body
     before its first draw and reads the model off the player itself. */
  var p2AsPlayer = true, p2NinjaPending = 0, p2NinjaSwaps = 0, p2GoPrim = 0;
  /* a rebuild that does not make the clone's prim match the player's would fire again
     the moment the settle expires, and again, building a body every ~620ms -- which is
     what filled the level with frozen ninjas. Three failures and following stops. */
  var p2NinjaTries = 0, p2NinjaWant = 0;
  /* ONE BODY PER NINJA, kept for the session. Every switch used to ask the engine for a
     ZLNKOBJ and four item duplicates and free nothing, and after a handful `p2 build`
     and slot 78/79 both began asserting ("breakpoint triggered") -- the pool was out.
     Keyed by PrimId: body, its p2Last and a COPY of its owned items. */
  var p2BodyCache = {};
  /* frames to wait after the body is built before any variant rebuild: `p2 go` is still
     running its own commands at that point */
  var p2VarSettle = 0;
  /* ⚠ THE COOLDOWN IS WHY THE HAT ARRIVES LATE. The hat mesh belongs to variant 2 and is
     skinned to bone 32, so it TRAVELS with the put-on animation -- but only if the clone
     already has the variant while the animation plays. At 120 frames (~0.8s) the detector
     misses the engine's first flip and catches a later one, so the clone's hat pops onto
     its head at the end instead of moving from its hand. Short by default, tunable.
     The author: "the hat is supposed to move to hiros head from his hand in the animation". */
  var p2VarCoolFrames = 8;
  /* ⚠ A FRESHLY RE-GRANTED ENTRY READS GARBAGE for a frame or two: the log showed
     'non-finite transform rejected' immediately after every variant rebuild, which reset
     the smoothing and dropped the clone onto its raw navmesh position -- part of the
     visible hitch when the hat goes on. So do not trust the entry for placement during a
     short grace window after a rebuild; use the navmesh position, which is always sane,
     and re-seed the smoothing from it. */
  var p2VarGrace = 0;
  function p2PartsInstall() {
    if (p2PartsHooked) return true;
    if (!S.dev) return false;
    try {
      var vtQ = S.dev.readPointer();
      /* EndScene (42) bounds a frame; DrawIndexedPrimitive (82) is the draw */
      Interceptor.attach(vtQ.add(82 * PS).readPointer(), { onEnter: function (a) {
        try {
          if (!p2PartsOn) return;
          var k = a[4].toInt32() + ',' + a[6].toInt32();
          p2PartsCur[k] = (p2PartsCur[k] || 0) + 1;
        } catch (e) { }
      }});
      Interceptor.attach(vtQ.add(42 * PS).readPointer(), { onEnter: function () {
        try {
          if (!p2PartsOn) return;
          /* fold this frame's counts into a histogram of "times drawn per frame" */
          for (var k in p2PartsCur) {
            var n = p2PartsCur[k];
            if (!p2PartsTot[k]) p2PartsTot[k] = {};
            p2PartsTot[k][n] = (p2PartsTot[k][n] || 0) + 1;
          }
          p2PartsCur = {};
          if (--p2PartsOn <= 0) p2PartsOn = 0;
          p2PartsFrames++;
        } catch (e) { }
      }});
      p2PartsHooked = 1;
      return true;
    } catch (e) { return false; }
  }
  /* which engine call the placement is inside, so an assert names itself */
  var p2Where = 'idle', p2ErrN = 0, p2ErrAt = {}, p2StepOff = false;
  var p2BadXform = 0;
  /* the source position updates every OTHER frame (~75Hz against ~150fps), so the
     clone advances in ~6-unit jumps: measured, and the whole of the jitter. */
  /* a gain at the REFERENCE frame time below, rescaled by the real frame time, so
     the same number behaves the same at 150fps and at 60. The author tuned 0.2 by eye. */
  var p2Smooth = 0.2, p2SmPos = null, p2SmSnap = 0;
  /* THE CLONE AS A REMOTE PLAYER. The session's own remote body is a PLACED ACTOR beamed to the
     network position -- the old implementation, with none of today's work: no ninja switching, no
     per-ninja animation collection, no weapons of its own. The clone has all three, so it can take
     the remote player's place; all it needs is to be told where that player IS instead of reading
     the local one. `p2 netfollow <pid>` does that, reading __mpPeerList which JS_MP exposes. */
  var p2NetPid = null, p2NetSeen = 0, p2NetPrim = 0;
  /* ===== THE CLONE IS THE REMOTE BODY, WITHOUT BEING ASKED =====
     A peer appears, so the clone is built and pointed at them, and the session's own
     borrowed-actor path stands down -- it dresses a level actor with MP_BODY_PRIM = 4779, so
     leaving it on draws a samurai for the same player.
     ⚠ Gated on the level being UP. During a join the previous level's player object is still
     there while the new one streams in, and building a body mid-load is what made the engine
     assert at 0x435131 with nothing of ours on the stack. */
  var p2CollByPrim = {}, p2CollSeenPrim = 0;   // which animation collection each model uses
  var p2NetAuto = true, p2NetAutoAt = 0, p2NetAutoTries = 0, p2NetPlrAt = 0;
  var p2LastPb = 0, P2_NET_SETTLE_MS = 4000;
  /* and frames before the peer's POSITION is used: the clone is built beside the local player, so
     teleporting a half-settled body across the level is the other half of that assert */
  var p2NetPlaceWarm = 0, P2_NET_PLACE_WARM = 45, p2NetArmAt = 0, p2NetGoneAt = 0;
  /* ⚠ WHOSE BODY IS THIS? A body built for a SESSION belongs to that session and is never driven
     by local data -- not placed from this player, not animated from this player, not for a frame.
     A body built by `p2 go` typed by hand is unowned and the test mode drives it as it always
     has. This flag is the whole difference between the two modes. */
  var p2NetOwned = false, p2NetPlacedOnce = false;
  /* ⚠ OFF BY DEFAULT, on evidence. The crash when the second player connects is the engine's
     tag assert at 0x45b1fe -- "cmp byte ptr [ebp+0xe], 5" -- on an object reachable from a draw
     entry, in the same millisecond as the build. The clone itself is built with that tag set and
     the validator satisfied (the build log says "tag +0x0e=5 (must be 5) validator=ok"); the
     DUPLICATED ITEMS are not, and they are what the build adds last. Stability first: the session
     clone is built without them, and `p2 netitems on` puts them back for testing. The test mode
     (`p2 go` by hand) is untouched and still gets everything. */
  /* ⚠ BACK ON, because the reason they crashed is now fixed rather than avoided: each duplicate
     is given m_Status 5 and has control bit 0x400 cleared, which is what the engine asserts for
     anything a draw entry can reach (0x45b1fe). `p2 netitems off` still builds a bare clone if a
     copy ever dies there again. */
  var p2NetItems = true;
  var p2NetYaw = null, p2NetHidden = false;   // their heading, eased; and the settling body hidden
  function p2LevelReady() {
    var pb = 0;
    try { pb = p2PlayerBody() >>> 0; } catch (e) { return false; }
    if (!pb) { p2NetPlrAt = 0; return false; }
    if (pb !== p2LastPb) { p2LastPb = pb; p2NetPlrAt = 0; return false; }   // a new level
    var holder = 0;
    try { holder = tlU32(ptr(pb), 0x1ac) >>> 0; } catch (e) { return false; }
    if (!holder) { p2NetPlrAt = 0; return false; }      // what JS_MP calls "still loading"
    var x = 0, y = 0, z = 0;
    try {
      x = ptr(holder).add(0x2a8).readFloat();
      y = ptr(holder).add(0x2ac).readFloat();
      z = ptr(holder).add(0x2b0).readFloat();
    } catch (e) { return false; }
    if (!isFinite(x) || (!x && !y && !z)) { p2NetPlrAt = 0; return false; }
    if (!p2NetPlrAt) { p2NetPlrAt = Date.now(); return false; }
    return Date.now() - p2NetPlrAt > P2_NET_SETTLE_MS;
  }
  /* ===== THEIR CLIPS =====
     A clip cannot travel as a pointer: measured, the two copies keep their clip arrays at
     different addresses (0 resolved / 57 missed). It travels as the numbers the .anm file itself
     defines -- frames, fps and the clip's offset into the animation data -- which came out
     identical in both copies for the same clip. */
  var p2NetAnimOn = true;
  var p2KeyOf = {}, p2ByLen = {}, p2KeyN = 0, p2KeyColl = 0;
  var p2MyKey = 0, p2MyFrame = 0, p2MyClipA = 0;
  var p2MySeg = 0, p2MySegSeq = 0, p2MySegKey = 0;
  var p2MyCf = 0, p2MyCr = 0, p2MyCo = 0, p2MySf = 0, p2MySr = 0, p2MySo = 0;
  var p2MyCi = -1, p2MySi = -1;      // the clip's index in the directory, and the segment's
  /* the clip this player plays while off the ground, per sword state -- learned, and used for a
     peer whose own jump clip cannot be resolved here */
  var p2JumpHdr = { 31: 0, 34: 0 }, p2JumpSaid = false, p2NetJumpN = 0;
  var p2NetClipKey = 0, p2NetHdrA = null, p2NetFrameA = 0, p2NetSegSeqA = -1;
  var p2NetDur = 0, p2NetActAt = 0, p2NetSegHold = 0, p2NetSegKeyAt = 0, p2NetSegLast = null;
  var p2NetPlayed = 0, p2NetMissed = 0, p2NetLenHit = 0, p2NetAmbig = 0, p2ActFnA = null;
  var p2NetIdxHit = 0, p2NetIdxMiss = 0;     // the directory index: resolved, and refused
  var p2NetSegKeyLast = 0, p2NetSegAt = 0, p2NetSegBusy = 0, p2NetSegMiss = 0;
  var p2NetIsSeg = false;     // the playing clip is an attack segment, so not kept alive
  /* their phase, applied through slot 104 -- off by default, because that slot is the one the
     notes say crashes a hand-built body */
  var p2NetSync = false, p2NetSyncN = 0, p2NetSyncErr = 0, p2SyncFnA = null;
  function p2ClipKeyA(hdr) {
    try {
      var h = 0x811c9dc5;
      var fs = [hdr.add(2).readU16(), hdr.add(4).readU16()];
      var off = tlU32(hdr, 0xc) >>> 0;
      for (var i = 0; i < 2; i++) {
        h = (h ^ (fs[i] & 0xff)) >>> 0;
        h = (h + ((h << 1) + (h << 4) + (h << 7) + (h << 8) + (h << 24))) >>> 0;
        h = (h ^ ((fs[i] >>> 8) & 0xff)) >>> 0;
        h = (h + ((h << 1) + (h << 4) + (h << 7) + (h << 8) + (h << 24))) >>> 0;
      }
      for (var b = 0; b < 4; b++) {
        h = (h ^ ((off >>> (b * 8)) & 0xff)) >>> 0;
        h = (h + ((h << 1) + (h << 4) + (h << 7) + (h << 8) + (h << 24))) >>> 0;
      }
      return h >>> 0;
    } catch (e) { return 0; }
  }
  /* ⚠ fps is a u16 AT +4: the word there is two halves (0x00010019 is fps 25 with a flag at +6),
     and reading it as a u32 rejected a third of the directory as "not a header". */
  function p2IsClipA(p) {
    try {
      var fr = p.add(2).readU16();
      if (fr < 1 || fr > 20000) return false;
      var fps = p.add(4).readU16();
      if (fps < 1 || fps > 240) return false;
      var off = tlU32(p, 0xc) >>> 0;
      return !!off && off < 0x8000000;
    } catch (e) { return false; }
  }
  function p2LenKeyA(fr, fps) { return (fr & 0xffff) * 1000 + (fps & 0x3ff); }
  /* ⚠ AN ANCHOR BOTH COPIES AGREE ON. An index relative to where MY walk stopped is useless to
     the other copy -- its walk stopped somewhere else. The clip with the lowest DATA OFFSET is a
     property of the .anm file, so it is the same clip in both; its content key identifies it
     exactly, and everything else can be expressed as a distance from it in 0x50 slots. */
  var p2AnchorKey = 0, p2AnchorAddr = 0, p2AnchorOff = 0;
  function p2KeyNoteA(hdr) {
    try {
      var k = p2ClipKeyA(hdr);
      if (!k) return;
      var a = hdr.toUInt32() >>> 0;
      if (p2KeyOf[k] === undefined) { p2KeyOf[k] = a; p2KeyN++; }
      try {
        var offA = tlU32(hdr, 0xc) >>> 0;
        if (offA && (!p2AnchorOff || offA < p2AnchorOff)) {
          p2AnchorOff = offA; p2AnchorAddr = a; p2AnchorKey = k;
        }
      } catch (eA) { }
      var lk = p2LenKeyA(hdr.add(2).readU16(), hdr.add(4).readU16());
      var l = p2ByLen[lk];
      if (l === undefined) p2ByLen[lk] = [a];
      else if (l.length < 8 && l.indexOf(a) < 0) l.push(a);
    } catch (e) { }
  }
  /* ONE WALK, 24 candidates a frame, and it stops. Seeded from a clip the PLAYER played: seeding
     from any ninja-family body walked a SAMURAI's directory in one copy (2131 keyed, 22 resolved),
     and which copy lost depended on iteration order. */
  var p2WalkLoA = 0, p2WalkHiA = 0, p2WalkDoneA = false, p2WalkMissLoA = 0, p2WalkMissHiA = 0;
  var p2WalkLoEndA = false, p2WalkHiEndA = false, p2WalkSeedA = 0, p2WalkNA = 0;
  var p2SeenA = {}, p2SeenNA = 0, p2SeedSaid = {};
  function p2KeyWalkA() {
    if (!p2NetAnimOn || p2WalkDoneA) return;
    /* ⚠ THE CLONE'S COLLECTION, not the player's. Resolution has to happen in the array the
       CLONE is playing from: once the peer switches ninja the clone is rebuilt with that ninja's
       collection, and a map keyed against the local player's array misses every clip of theirs --
       which is "other ninjas don't have their animations". The player's collection is only the
       fallback, for before a clone exists. */
    var coll = 0;
    try {
      if (p2Follow) coll = tlU32(p2Follow, 0x88) >>> 0;
      if (!coll) {
        var pbW = p2PlayerBody();
        coll = pbW ? (tlU32(ptr(pbW), 0x88) >>> 0) : 0;
      }
    } catch (e) { return; }
    if (!coll) return;
    if (coll !== p2KeyColl) {           // a ninja switch: this is another directory
      p2KeyColl = coll; p2KeyOf = {}; p2ByLen = {}; p2KeyN = 0;
      p2AnchorKey = 0; p2AnchorAddr = 0; p2AnchorOff = 0;
      p2WalkSeedA = 0; p2WalkDoneA = false; p2WalkNA = 0;
      p2WalkMissLoA = p2WalkMissHiA = 0; p2WalkLoEndA = p2WalkHiEndA = false;
    }
    if (!p2WalkSeedA) {
      var lo = 0;
      for (var k in p2SeenA) {
        if ((p2SeenA[k] >>> 0) !== coll) continue;
        var v = k >>> 0;
        if (!lo || v < lo) lo = v;
      }
      if (!lo) {
        /* ⚠ NO SEED. The walk needs one clip this copy has actually played from this collection,
           and only the local player wearing that ninja provides it. Say so once, because
           otherwise it shows up as the clone silently having no animation. */
        if (!p2SeedSaid[coll]) {
          p2SeedSaid[coll] = 1;
          pushLine('p2 netanim: no clip has been played from this ninja-s collection in this copy,');
          pushLine('  so its animation directory cannot be found and their clips cannot resolve.');
          pushLine('  Wear that ninja once here and it is remembered for the rest of the session.');
          log('p2 netanim: no seed for collection 0x' + coll.toString(16));
        }
        return;
      }
      p2WalkLoA = p2WalkHiA = p2WalkSeedA = lo;
    }
    var budget = 24;
    while (budget-- > 0) {
      if (++p2WalkNA > 16384) { p2WalkDoneA = true; return; }
      if (!p2WalkLoEndA) {
        var d = (p2WalkLoA - 0x50) >>> 0;
        if (!d || (p2WalkSeedA - d) > 0x80000 || p2WalkMissLoA > 512) p2WalkLoEndA = true;
        else {
          p2WalkLoA = d;
          if (p2IsClipA(ptr(d))) { p2KeyNoteA(ptr(d)); p2WalkMissLoA = 0; }
          else p2WalkMissLoA++;
        }
      }
      if (!p2WalkHiEndA) {
        var u = (p2WalkHiA + 0x50) >>> 0;
        if ((u - p2WalkSeedA) > 0x80000 || p2WalkMissHiA > 512) p2WalkHiEndA = true;
        else {
          p2WalkHiA = u;
          if (p2IsClipA(ptr(u))) { p2KeyNoteA(ptr(u)); p2WalkMissHiA = 0; }
          else p2WalkMissHiA++;
        }
      }
      if (p2WalkLoEndA && p2WalkHiEndA) {
        p2WalkDoneA = true;
        log('p2 clips: ' + p2KeyN + ' keyed, 0x' + p2WalkLoA.toString(16) + '..0x' +
            p2WalkHiA.toString(16) + ' (collection 0x' + coll.toString(16) + ')');
        return;
      }
    }
  }
  /* their clip -> a header here: the exact clip, or one of the same length and rate (which is what
     carries the clips whose data offset is per-process) */
  function p2NetResolveA(key, fr, fps, off, idx, ak) {
    var a = (key ? p2KeyOf[key >>> 0] : undefined);
    if (a !== undefined) { try { return ptr(a >>> 0); } catch (e) { return null; } }
    /* ⚠ THE DIRECTORY INDEX, VALIDATED. The arrays are laid out identically in both copies, so
       entry N here is their entry N -- and unlike a length match this can be CHECKED: the header
       at that slot must report the frame count and rate they sent. A wrong index is refused, so
       this cannot hand the engine the wrong clip. */
    /* their anchor, resolved by content here; the index is a distance from it in slots */
    var anchorHere = (ak ? p2KeyOf[ak >>> 0] : undefined);
    if (idx !== undefined && idx !== null && idx > -32768 && anchorHere !== undefined) {
      try {
        var cand = ptr(((anchorHere >>> 0) + idx * 0x50) >>> 0);
        if (p2IsClipA(cand) &&
            (!fr || cand.add(2).readU16() === (fr & 0xffff)) &&
            (!fps || cand.add(4).readU16() === (fps & 0xffff))) {
          p2NetIdxHit++;
          return cand;
        }
        p2NetIdxMiss++;
      } catch (eI) { }
    }
    if (!fr || !fps) return null;
    var l = p2ByLen[p2LenKeyA(fr, fps)];
    if (!l || !l.length) return null;
    /* an exact data offset is still the right clip wherever it turns up */
    var usable = [];
    for (var i = 0; i < l.length; i++) {
      var p = ptr(l[i] >>> 0);
      if (!p2IsClipA(p)) continue;
      if (off && (tlU32(p, 0xc) >>> 0) === (off >>> 0)) { p2NetLenHit++; return p; }
      usable.push(p);
    }
    /* ⚠ ONLY WHEN IT IS UNAMBIGUOUS. Picking the nearest data offset among several clips of the
       same length and rate is a guess, and a guess is what makes the clone "switch to the wrong
       one". With more than one candidate, leave their clip unresolved: the body keeps what it is
       playing, which is wrong-but-plausible rather than confidently wrong. */
    if (usable.length !== 1) { p2NetAmbig++; return null; }
    p2NetLenHit++;
    return usable[0];
  }
  /* ===== THEIR SWORD, DRAWN OR SHEATHED =====
     This is the mirror that crashed at 0x45e00a (an attach-table walk) on a body 175ms old, so it
     comes back with the conditions it was missing: a settled body, a bone that actually changed,
     and the peer's bone rather than the local player's. Bone 31 is the hand, 34 the back. */
  var p2NetSheathAt = 0, p2NetSheathBone = 0, p2SheathSaid = false;
  function p2NetSheath(pr) {
    try {
      if (!p2Follow || !p2Own || p2MirrorBusy) return;
      var want = pr.wb | 0;
      if (want !== 31 && want !== 34) return;
      if (p2NetArmAt || p2NetPlaceWarm > 0 || p2VarGrace > 0) return;
      var now2 = Date.now();
      if (!p2NetSheathAt) { p2NetSheathAt = now2; return; }   // some life before touching it
      if (now2 - p2NetSheathAt < 600) return;
      var own = p2Own['Sword_Hiro_01'];
      if (!own || !own.geom) return;
      if ((own.bone >>> 0) === want) { p2NetSheathBone = want; return; }
      var byB = p2ByBone['Sword_Hiro_01'] || {};
      var rec = byB[want];
      var approx = false;
      if (!rec) {
        /* ⚠ THE OTHER BONE'S TRANSFORM, rather than nothing. The engine attaches the sword at
           bone 34 (back) and bone 31 (hand) at different moments, so on a fresh session only the
           state the level loaded in has been captured -- and returning here silently is exactly
           what "the clone doesn't know whether the sword is out" looks like. Both are the same
           sword on the same skeleton, so the other bone's matrix puts it in the right place to
           within an orientation; the real one replaces it as soon as it has been seen. */
        var other = (want === 31) ? 34 : 31;
        rec = byB[other];
        approx = true;
        if (!p2SheathSaid) {
          p2SheathSaid = true;
          pushLine('p2 netfollow: no transform captured for sword bone ' + want + ' yet --');
          pushLine('  using the one from bone ' + other + ' for now. Draw and sheathe your own');
          pushLine('  sword once in this copy and the exact one gets recorded.');
          log('p2 netfollow: sword bone ' + want + ' has no captured transform; using ' + other);
        }
      }
      if (!rec) return;                       // neither bone has been seen at all
      if (!p2DetFn) {
        p2DetFn = new NativeFunction(ptr(0x77c124).add(123 * PS).readPointer(),
                                     'void', ['pointer', 'pointer', 'uint'], 'thiscall');
      }
      if (!p2GiveMat) {
        p2GiveMat = Memory.alloc(36); p2GivePos = Memory.alloc(12);
        p2Keep.push(p2GiveMat, p2GivePos);
      }
      p2MirrorBusy = true;
      try {
        var attF = new NativeFunction(ptr(tlU32(p2Follow, 0) >>> 0).add(122 * PS).readPointer(),
                                      'bool',
                                      ['pointer', 'pointer', 'uint', 'pointer', 'pointer'],
                                      'thiscall');
        p2DetFn(p2Follow, ptr(own.geom), own.bone >>> 0);
        for (var m = 0; m < 9; m++) {
          p2GiveMat.add(m * 4).writeFloat(rec.mat.length === 9 ? rec.mat[m]
                                           : (m % 4 === 0 ? 1.0 : 0.0));
        }
        for (var v = 0; v < 3; v++) p2GivePos.add(v * 4).writeFloat(rec.pos[v]);
        attF(p2Follow, ptr(own.geom), want, p2GiveMat, p2GivePos);
        own.bone = want;
        p2NetSheathBone = want;
        log('p2 netfollow: their sword is ' + (want === 31 ? 'drawn' : 'sheathed') +
            ' -- moved the clone-s to bone ' + want + (approx ? ' (approximate transform)' : ''));
      } finally { p2MirrorBusy = false; }
    } catch (e) { p2MirrorBusy = false; }
  }
  function p2NetAnimA(pr) {
    if (!p2NetAnimOn || !p2Follow || p2MirrorBusy) return;
    if (p2VarGrace > 0 || p2NetPlaceWarm > 0) return;   // a settling body is not animated
    p2MirrorBusy = true;
    try {
      if (!p2ActFnA) {
        p2ActFnA = new NativeFunction(ptr(0x77c124).add(101 * 4).readPointer(),
                                      'pointer', ['pointer', 'pointer', 'int'], 'thiscall');
      }
      var now = Date.now();
      /* AN ATTACK FIRST: a segment is an event, and their blend goes silent while they swing --
         so the clip they report stays the walk they were in and must not cancel the swing. */
      var seq = pr.seg_seq | 0;
      if (seq !== p2NetSegSeqA) {
        p2NetSegSeqA = seq;
        /* ⚠ ONE SWING IS ONE SWING, AND IT LASTS AS LONG AS ITS CLIP. The engine issues slot 100
           several times for one attack -- a chain, and the chain ALTERNATES headers (0x4e235000
           and 0xfe4b5e00 take turns in the logs), so a key match alone let the second segment of
           the same swing restart the clip and read as another hit. While a segment is still
           playing (80% of its own frames/fps, floored at 250ms) another is absorbed; a real second
           swing arrives after that, since a sword segment is 11-25 frames at 25fps. */
        var segK = pr.seg_key >>> 0;
        if (p2NetSegBusy && now < p2NetSegBusy) return;
        if (segK && segK === p2NetSegKeyLast && (now - p2NetSegAt) < 300) return;
        p2NetSegKeyLast = segK; p2NetSegAt = now;
        var hs = p2NetResolveA(segK, pr.sf | 0, pr.sr | 0, pr.so >>> 0,
                               (pr.si === undefined ? -32768 : (pr.si | 0)), pr.ak >>> 0);
        /* ⚠ NO SUBSTITUTION. Slot 100 is the SEGMENT path, not the attack path: an attack uses
           it, and so does putting the hat on, and so do other one-shots. Playing "the last swing
           that resolved" in place of an unresolvable segment therefore made the hat -- and
           anything else of that shape -- come out as a sword swing on the other screen. An
           unresolvable segment now plays nothing and the body keeps what it has. */
        if (!hs) p2NetSegMiss++;
        if (hs) {
          p2ActFnA(p2Follow, hs, 3);
          p2LastHdr = hs.toUInt32() >>> 0;
          /* how long this swing runs, so the rest of its own chain cannot restart it */
          /* ⚠ SHORT. This window exists to absorb the SECOND SEGMENT OF ONE SWING, which
             arrives within a frame or two. At 80% of the clip's length it also swallowed the
             strike that follows a draw-sword segment -- so the clone drew the sword and never
             hit. Half the length, capped at 200ms. */
          try {
            var fS = hs.add(2).readU16(), rS = hs.add(4).readU16();
            var durS = (fS > 0 && rS > 0) ? Math.round((fS / rS) * 500) : 0;
            p2NetSegBusy = now + Math.max(120, Math.min(200, durS));
          } catch (eSB) { p2NetSegBusy = now + 120; }
          /* ⚠ A ONE-SHOT. The keep-alive re-triggers the current clip after p2NetDur, which is
             right for locomotion (a wrap can fall between two 20Hz samples) -- but p2NetDur was
             still holding the previous LOCOMOTION clip's length, so the attack was fired again
             after that and then cut off by their next clip. An attack is not kept alive. */
          p2NetIsSeg = true;
          p2NetSegLast = hs; p2NetHdrA = hs; p2NetActAt = now;
          p2NetSegHold = now + 700; p2NetSegKeyAt = pr.clip_key >>> 0;
          p2NetPlayed++;
          return;
        }
      }
      if (p2NetSegHold && now < p2NetSegHold) {
        if ((pr.clip_key >>> 0) === p2NetSegKeyAt) return;   // the swing keeps playing
        p2NetSegHold = 0;
      }
      var key = pr.clip_key >>> 0;
      if (!key) return;
      var fr = (typeof pr.frame === 'number' && isFinite(pr.frame)) ? pr.frame : 0;
      var fresh = (key !== p2NetClipKey) || (fr < p2NetFrameA - 0.01);
      p2NetFrameA = fr;
      /* ===== HOW FAR INTO THE CLIP THEY ARE =====
         Their `frame` is the clip's normalised position, read from the engine's own per-frame call
         on their side. Applying it is slot 104, which sets the frame of an ALREADY ACTIVE clip --
         and this project's note is explicit: "⚠ NEVER call slot 100 or slot 104 on our body --
         both crash the game natively". So: opt-in (`p2 netsync on`), only when the clone is
         holding that exact header, only on a settled body, never on an attack segment. */
      if (p2NetSync && !fresh && !p2NetIsSeg && p2NetHdrA && fr > 0 && fr < 1) {
        try {
          if (!p2SyncFnA) {
            p2SyncFnA = new NativeFunction(ptr(0x77c124).add(104 * PS).readPointer(),
                                           'void', ['pointer', 'pointer', 'float'], 'thiscall');
          }
          p2SyncFnA(p2Follow, p2NetHdrA, fr);
          p2NetSyncN++;
        } catch (eSy) { p2NetSyncErr++; }
      }
      if (fresh) {
        var hc = p2NetResolveA(key, pr.cf | 0, pr.cr | 0, pr.co >>> 0,
                               (pr.ci === undefined ? -32768 : (pr.ci | 0)), pr.ak >>> 0);
        if (!hc) {
          p2NetMissed++;
          /* ⚠ A JUMP IS IDENTIFIABLE WITHOUT RESOLVING IT. If they are off the ground -- their
             entry position above their navmesh position, the same measure that carries a jump over
             the wire -- play the jump clip this copy has seen its own player use, matched to their
             sword state. Better than sliding upwards in a run cycle, and only while airborne. */
          try {
            if (pr.pe && pr.pe.length === 3 && pr.p && (pr.pe[1] - pr.p[1]) > 25) {
              var jb2 = ((pr.wb | 0) === 31 || (pr.wb | 0) === 34) ? (pr.wb | 0) : 34;
              var jh = p2JumpHdr[jb2] || p2JumpHdr[34] || p2JumpHdr[31];
              if (jh && jh !== (p2NetHdrA ? (p2NetHdrA.toUInt32() >>> 0) : 0)) {
                var jp = ptr(jh >>> 0);
                if (p2IsClipA(jp)) {
                  p2ActFnA(p2Follow, jp, 3);
                  p2LastHdr = jh >>> 0;
                  p2NetHdrA = jp; p2NetActAt = now; p2NetIsSeg = true;   // a one-shot
                  p2NetJumpN++;
                }
              }
            }
          } catch (eJ2) { }
          return;
        }
        p2ActFnA(p2Follow, hc, 3);
        p2LastHdr = hc.toUInt32() >>> 0;
        p2NetClipKey = key; p2NetHdrA = hc; p2NetActAt = now; p2NetPlayed++;
        p2NetIsSeg = false;                  // locomotion: this one may be kept alive
        try {
          var fA = hc.add(2).readU16(), rA = hc.add(4).readU16();
          p2NetDur = (fA > 0 && rA > 0) ? Math.round((fA / rA) * 1000) : 0;
        } catch (eD) { p2NetDur = 0; }
      } else if (p2NetHdrA && !p2NetIsSeg && p2NetDur > 0 && (now - p2NetActAt) > p2NetDur) {
        /* a wrap can fall between two 20Hz samples, and a one-shot would end in a pose --
           ⚠ BUT ONLY WHILE THEY ARE MOVING. When they stop, their idle clip may not resolve here
           (unkeyed, or ambiguous by length), nothing replaces the run, and this restarted the run
           cycle for ever: the clone running on the spot. Their speed is set to exactly 0 the
           moment they stop ("Stop is a state edge, not something to ease out over several
           packets"), so it is the right thing to ask. */
        var movingN = (typeof pr.speed === 'number') ? (pr.speed > 0) : true;
        if (movingN) {
          p2ActFnA(p2Follow, p2NetHdrA, 3);
          p2NetActAt = now;
        }
      }
    } catch (e) { }
    finally { p2MirrorBusy = false; }
  }
  /* ===== AND THE REST OF WHAT A BODY NEEDS =====
     The RENDER ENTRY position, because the navmesh position "does not move for root motion, which
     is why the clone neither jumped nor stepped forward into a sword swing" -- the jump height
     lives only there. And the variant, because the hat is variant 2 and the clone must wear
     THEIRS, not the local player's. Both sampled on the render thread, in the follow tick. */
  var p2MyEntry = null, p2MyVariant = 0, p2MyWBone = 0, p2MyWAt = 0, p2BoneIdFn2 = null;
  function p2MySampleB(pb) {
    try {
      p2MyVariant = tlU32(ptr(pb), 0x4c) >>> 0;
      var ep = p2EntryPos(ptr(pb));
      if (ep) p2MyEntry = ep;
      /* ⚠ WHICH BONE MY SWORD IS ON -- a native call (slot 124) with a CAPTURED geom pointer, so
         once a second and only while that geom still looks like one. p2PlayerSword comes from the
         attach capture and is never revalidated; after a level reload it is a dangling pointer. */
      var nowW = Date.now();
      /* ⚠ 150ms, NOT A SECOND. The draw animation arrives with the clip stream at 20Hz, so a
         once-a-second bone read left the clone playing the draw and keeping the sword on its back
         for up to a second -- "the animation plays but the sword doesn't come out". Six native
         calls a second is nothing; the validity check below is what the throttle was protecting. */
      if (p2PlayerSword && (nowW - p2MyWAt) > 150) {
        p2MyWAt = nowW;
        /* ⚠ THE GUARD WAS THE BUG. It demanded a vtable in 0x400000..0x900000 AND a non-zero
           control word, and threw the sword away four milliseconds after giveown captured it --
           so slot 124 was never asked and the other copy never learned where the sword was. A
           geom's control word may legitimately be zero, and the range was a guess.
           What the guard is actually for is protecting a native call from a DANGLING pointer, and
           that only needs: the memory reads, and the first word points into the module's
           read-only data where this exe keeps its vtables (0x77c124 ZLNKOBJ, 0x7a29d4
           ZFFItemWeapon, 0x7a27cc ZFFItem). */
        /* ⚠ A BASE GEOM HAS NO VTABLE. Its first word read as 0x3f14a962 -- a float -- because
           `bg` is a plain struct read by field (+0x68 PrimId, +0x3c control, +0x50 parent, +0x6c
           name); only the script object `zg` carries a vtable. The field every geom has is the
           PrimId, and a freed or wrong pointer will not read as a sane one, which is all this
           guard is for: keeping a dangling pointer out of a native call. */
        var okG = false, vtG = 0;
        try {
          vtG = tlU32(ptr(p2PlayerSword), 0x68) >>> 0;
          okG = (vtG > 0 && vtG < 65536);
        } catch (eG) { okG = false; }
        if (okG) {
          if (!p2BoneIdFn2) {
            p2BoneIdFn2 = new NativeFunction(ptr(0x77c124).add(124 * PS).readPointer(),
                                             'uint', ['pointer', 'pointer'], 'thiscall');
          }
          var b = p2BoneIdFn2(ptr(pb), ptr(p2PlayerSword)) >>> 0;
          if (b === 31 || b === 34) p2MyWBone = b;     // the only two the engine uses
        } else {
          log('p2: sword geom 0x' + (p2PlayerSword >>> 0).toString(16) + ' rejected -- its' +
              ' PrimId reads ' + vtG + ', which is not a prim. Dropped.');
          p2PlayerSword = 0;
        }
      }
    } catch (e) { }
  }
  globalThis.__p2MyAnim = function () {
    if (!p2MyKey && !p2MySegKey && !p2MyEntry) return null;
    return { clip: p2MyClipA, frame: p2MyFrame, seg: p2MySeg, seg_seq: p2MySegSeq,
             clip_key: p2MyKey >>> 0, seg_key: p2MySegKey >>> 0,
             cf: p2MyCf | 0, cr: p2MyCr | 0, co: p2MyCo >>> 0,
             sf: p2MySf | 0, sr: p2MySr | 0, so: p2MySo >>> 0,
             pe: p2MyEntry, vid: p2MyVariant | 0, wb: p2MyWBone | 0,
             ci: p2MyCi | 0, si: p2MySi | 0, ak: p2AnchorKey >>> 0 };
  };
  /* ===== THE TIME-STOP =====
     Hiro's special is a ZNinjaKujiMagicTimeWarp, and the symbols name what it drives:
     ZSysInterface::Set_TimeMultiplier / Get_TimeMultiplier / Reset_TimeMultiplier_Lock -- one
     multiplier behind both the ability and the inventory wheel. Its retail address is not in hand
     and guessing addresses has crashed this game today, so the global is found by BEHAVIOUR: a
     word that rests at exactly 1.0f, drops into [0, 0.5] and STAYS there is a time multiplier. A
     blend weight or a fade moves continuously and never parks. */
  var TM_ONE = 0x3f800000, TM_RVA = 0x419000, TM_LEN = 0x1d04dc;
  /* ⚠ ON BY DEFAULT. The slow-down removal needed arming by hand, which is why it was still
     slowing down; the scan is 64 KB a frame and the watch re-reads a few hundred words every
     fourth frame, so there is nothing to save by leaving it off. `timestop off` restores it. */
  var tmArmed = true, tmHold = {}, tmLow = {}, tmCands = null, tmScanAt = 0, tmAt = 0;
  var tmSaid = 0, tmTickN = 0;
  /* ⚠ .data IS NOT ENOUGH, and that is why this never fired. Set_TimeMultiplier is a MEMBER of
     ZSysInterface, so the value sits in a heap object. The sweep now covers the module's .data
     first (cheap, and where a static would be) and then writable heap regions.
     Bounded deliberately: a frame's worth at a time, big regions skipped, and a ceiling on the
     total, because a full address-space sweep in one frame is a freeze and this runs in game. */
  /* ⚠ OFF until asked for (`timestop hunt`). A wrong guess in .data does nothing; a wrong
     guess on the heap writes into someone else's object, and the first attempt killed the game
     eight addresses in. */
  var tmHeap = false;
  var tmSeenLow = {};                        // candidate -> the value it parked at
  var tmRanges = null, tmRangeI = 0;
  var TM_REGION_MAX = 64 * 1024 * 1024;     // skip anything enormous: not where a counter lives
  var TM_SWEEP_MAX = 192 * 1024 * 1024;     // and stop after this much in total
  var tmSwept = 0;

  function tmBuildRanges() {
    var out = [{ base: Process.getModuleByName('ninja.exe').base.add(TM_RVA), size: TM_LEN,
                 what: '.data' }];
    try {
      if (!tmHeap) return out;               // .data only, unless `timestop hunt`
      var rs = Process.enumerateRanges('rw-');
      for (var i = 0; i < rs.length; i++) {
        var r = rs[i];
        if (r.size > TM_REGION_MAX || r.size < 0x1000) continue;
        if (r.file) continue;               // mapped files: .data is already covered above
        out.push({ base: r.base, size: r.size, what: 'heap' });
      }
    } catch (e) { }
    return out;
  }
  function tmScanStep() {
    /* 64 KB a frame: the whole section at once cost 92ms in a single frame */
    try {
      if (tmRanges === null) { tmRanges = tmBuildRanges(); tmRangeI = 0; tmScanAt = 0; }
      while (tmRangeI < tmRanges.length) {
        var reg = tmRanges[tmRangeI];
        var len = Math.min(0x10000, reg.size - tmScanAt);
        if (len <= 0) { tmRangeI++; tmScanAt = 0; continue; }
        var buf = null;
        try { buf = reg.base.add(tmScanAt).readByteArray(len); } catch (eR) { buf = null; }
        if (buf) {
          var words = new Uint32Array(buf, 0, (len >>> 2));
          var baseU = reg.base.toUInt32() >>> 0;
          for (var i = 0; i < words.length; i++) {
            if (words[i] === TM_ONE && tmCands.length < 65536) {
              tmCands.push((baseU + tmScanAt + i * 4) >>> 0);
            }
          }
        }
        tmScanAt += len;
        tmSwept += len;
        if (tmSwept >= TM_SWEEP_MAX) { tmRangeI = tmRanges.length; }
        return;                             // one slice per frame
      }
      log('timestop: watching ' + tmCands.length + ' word(s) that rest at 1.0 (' +
          (tmSwept / 1048576).toFixed(0) + ' MB of .data and heap swept). Open the ninja wheel ' +
          'or use the special once and the slow-down will be found and held at 1.0.');
      tmScanAt = -1;                        // done
    } catch (e) { tmScanAt = -1; }
  }
  function tmTick() {
    if (!tmArmed) return;
    /* hold what has been proved, every frame -- that IS the removal */
    for (var h in tmHold) {
      try {
        var hp = ptr(h >>> 0);
        if ((hp.readU32() >>> 0) !== TM_ONE) hp.writeU32(TM_ONE);
      } catch (e) {
        /* ⚠ heap addresses can be freed and unmapped under us -- that is the cost of looking
           outside .data. A read that throws means this one is gone; stop holding it rather than
           throwing every frame for the rest of the session. */
        delete tmHold[h];
      }
    }
    if (tmCands === null) { tmCands = []; tmScanAt = 0; return; }
    if (tmScanAt >= 0) { tmScanStep(); return; }
    if ((++tmTickN & 3) !== 0) return;      // the watch does not need every frame
    var n = Math.min(512, tmCands.length);
    for (var i = 0; i < n; i++) {
      if (tmAt >= tmCands.length) tmAt = 0;
      var a = tmCands[tmAt++] >>> 0;
      if (tmHold[a]) continue;
      var v = 0;
      try { v = ptr(a).readFloat(); } catch (e) { continue; }
      if (v >= 0 && v <= 0.5) {
        tmLow[a] = (tmLow[a] || 0) + 1;
        if (tmLow[a] >= 10) tmSeenLow[a] = v;    // noted, NOT held: see below
      } else if (v === 1.0) {
        /* ⚠ THE ROUND TRIP IS THE PROOF. A time multiplier comes back to 1.0 by itself when the
           wheel closes or the spell ends; a freed or cleared buffer never does. Writing on the
           way DOWN is what killed the game -- three consecutive zeroed words looked like three
           multipliers. */
        if (tmSeenLow[a] !== undefined && !tmHold[a]) {
          var was = tmSeenLow[a];
          delete tmSeenLow[a];
          /* and one number, not a run: if the words either side did the same thing at the same
             time, this is a buffer being cleared, not a multiplier */
          var runNeighbour = (tmSeenLow[(a - 4) >>> 0] !== undefined) ||
                             (tmSeenLow[(a + 4) >>> 0] !== undefined) ||
                             (tmHold[(a - 4) >>> 0] === 1) || (tmHold[(a + 4) >>> 0] === 1);
          if (runNeighbour) {
            if (tmSaid < 8) {
              tmSaid++;
              log('timestop: 0x' + a.toString(16) + ' moved with its neighbours -- a buffer, ' +
                  'not a time multiplier; left alone');
            }
          } else {
            tmHold[a] = 1;
            if (tmSaid < 8) {
              tmSaid++;
              log('timestop: 0x' + a.toString(16) + ' went 1.0 -> ' + was.toFixed(3) +
                  ' -> 1.0 on its own -- that is a time multiplier, holding it at 1.0');
              pushLine('timestop: found a time multiplier at 0x' + a.toString(16) +
                       ' (it dipped to ' + was.toFixed(3) + ' and came back) -- held at 1.0.');
            }
          }
        }
        tmLow[a] = 0;
      }
    }
  }
  function p2NetAutoTick() {
    if (!p2NetAuto) return;
    /* the legacy path must not borrow an actor while this is armed: its sweep is expensive and
       its body is a samurai */
    try { globalThis.__mpBodiesOff = true; } catch (eB) { }
    if (p2NetPid !== null) return;
    if (!p2LevelReady()) return;
    if (p2CmdBusy || p2VarSettle > 0) return;
    var now = Date.now();
    if (now - p2NetAutoAt < 2000) return;
    var peers = [];
    try {
      if (typeof globalThis.__mpPeerList !== 'function') return;
      peers = globalThis.__mpPeerList() || [];
    } catch (e) { return; }
    var pick = null;
    for (var i = 0; i < peers.length; i++) {
      var pr = peers[i];
      if (!pr || !pr.p || pr.p.length !== 3) continue;
      if (!isFinite(pr.p[0]) || (!pr.p[0] && !pr.p[1] && !pr.p[2])) continue;
      pick = pr; break;                      // one clone, so the first real one
    }
    if (!pick) return;
    p2NetAutoAt = now;
    if (p2NetAutoTries >= 3) {
      if (p2NetAutoTries === 3) {
        p2NetAutoTries++;
        pushLine('p2 netfollow: three builds failed, so the automatic takeover has stopped.');
        pushLine('  `p2 go` by hand to see which step stops, then `p2 netfollow ' + pick.pid + '`.');
      }
      return;
    }
    if (!p2Follow) {
      p2NetAutoTries++;
      log('p2 netfollow: player ' + pick.pid + ' is in the session -- building the clone (try ' +
          p2NetAutoTries + ')');
      try { runCommand('p2 go'); } catch (eG) { log('p2 netfollow: p2 go threw -- ' + eG); }
      if (!p2Follow) return;                 // try again on the next pass
      /* ⚠ AND STOP THERE FOR A FEW FRAMES. Building the body and taking it over in one frame
         crashed the game one millisecond after the takeover: the engine asserts on a degenerate
         rotation (0x435131), and a body just spliced into the room has not had its transform
         written yet. Let the ordinary follow path drive it first. */
      p2NetOwned = true;             // built for the session: local data never drives it
      p2NetPlacedOnce = false;
      p2NetArmAt = Date.now();
      /* ⚠ AND OUT OF SIGHT WHILE IT SETTLES. The body must exist and be updated by the engine for
         a moment before it can be driven -- that is what stopped the build-and-takeover crash --
         but there is no reason to watch it follow this player and then jump. Park the entry far
         below, the same trick a retired body uses, and place it at the peer on takeover. */
      try {
        var gH = tlU32(p2Follow, 4) >>> 0;
        if (gH) {
          var eH = p2EntryByDrawId(gH);
          if (eH) {
            ptr(eH).add(0x34).writeFloat(0);
            ptr(eH).add(0x38).writeFloat(-100000);
            ptr(eH).add(0x3c).writeFloat(0);
            p2NetHidden = true;
          }
        }
      } catch (eH2) { }
      log('p2 netfollow: clone built -- out of sight until it settles');
      return;
    }
    if (p2NetArmAt && (Date.now() - p2NetArmAt) < 80) return;    // a blink: the engine writes
                                                                 // the body's transform once
    p2NetArmAt = 0;
    p2NetPid = pick.pid;
    /* it stays hidden until a real position for them arrives; the first placement reveals it
       where they are, which is what "only show after it spawns in" means */
    p2NetPrim = 0; p2NetSeen = 0; p2SmPos = null;
    p2NetPlaceWarm = P2_NET_PLACE_WARM;
    p2NetAutoTries = 0;
    pushLine('p2 netfollow: player ' + pick.pid + ' ("' + (pick.name || '?') +
             '") joined -- the clone is THEIR body now');
    pushLine('  their position, facing and ninja. The legacy borrowed body is put away.');
    log('p2 netfollow: automatic takeover for pid ' + pick.pid);
  }
  /* ⚠ READ THE PEER AT THE RATE IT ARRIVES. __mpPeerList rebuilds a list from JS_MP's table on
     every call; at 150fps against a 20Hz snapshot, seven reads in eight were of data that could
     not have changed. */
  var p2PeerCache = null, p2PeerCacheAt = 0, p2PeerCacheFor = null;
  /* ---- HOW FAR BEHIND THE CLONE IS DRAWN ------------------------------------------------
     -1 = automatic: one and a half update intervals, taken from the rate the server says it runs
     at. 0 = off (the newest sample, which steps). Anything else is a delay in milliseconds.
     One and a half, not one: at exactly one interval the interpolator runs out of samples
     whenever a packet is a few ms late, and a starved interpolator is a stutter. */
  var p2Interp = -1;
  var p2InterpOut = {};        // the record handed out; reused so a 150Hz caller allocates nothing
  var p2InterpHits = 0, p2InterpMiss = 0;

  function p2InterpMs() {
    if (p2Interp === 0) return 0;
    if (p2Interp > 0) return p2Interp;
    var hz = 20;
    try { if (globalThis.__mpTickHz) hz = globalThis.__mpTickHz | 0; } catch (e) { }
    if (hz < 5) hz = 5; else if (hz > 60) hz = 60;
    return Math.round(1500 / hz);
  }

  function p2InterpRow(pid, row) {
    if (!row) return row;
    var ms = p2InterpMs();
    if (ms <= 0 || typeof globalThis.__mpPeerPosAt !== 'function') return row;
    var at = null;
    try { at = globalThis.__mpPeerPosAt(pid, ms); } catch (e) { at = null; }
    if (!at || !at.p) { p2InterpMiss++; return row; }
    p2InterpHits++;
    var view = p2InterpOut;
    for (var k in row) view[k] = row[k];     // the anim fields stay as they arrived
    view.p = at.p;
    if (at.pe) view.pe = at.pe;
    if (typeof at.h === 'number') view.h = at.h;
    view.interp = true;
    return view;
  }

  function p2NetPeer(pid) {
    return p2InterpRow(pid, p2NetPeerCached(pid));
  }
  function p2NetPeerCached(pid) {
    var nowP = Date.now();
    if (p2PeerCache !== null && p2PeerCacheFor === pid && (nowP - p2PeerCacheAt) < 40) {
      return p2PeerCache;
    }
    p2PeerCacheAt = nowP; p2PeerCacheFor = pid; p2PeerCache = null;
    return p2NetPeerRaw(pid);
  }
  function p2NetPeerRaw(pid) {
    try {
      if (typeof globalThis.__mpPeerList !== 'function') return null;
      var l = globalThis.__mpPeerList() || [];
      for (var i = 0; i < l.length; i++) {
        if (String(l[i].pid) === String(pid)) { p2PeerCache = l[i]; return p2PeerCache; }
      }
    } catch (e) { }
    return null;
  }
  var P2_SM_REF_MS = 6.5, p2SmLast = 0, p2SmDt = 6.5;
  try {
    Interceptor.attach(ptr(dcva(0x527410)), { onEnter: function (a) {
      try {
        p2AttachN++;
        /* the player gets its own budget: the first run filled a shared 64-record cap with
           samurai weapons and dropped Hiro's sword and hat */
        var isMe = (this.context.ecx.toUInt32() >>> 0) === (p2PlayerBody() >>> 0);
        if (isMe) { if (p2MyAttaches.length >= 48) return; }
        else if (p2Attaches.length >= 48) return;
        var geom = a[0], mat = a[2], pos = a[3];
        var rec = { self: this.context.ecx.toUInt32() >>> 0,
                    geom: geom.isNull() ? 0 : (geom.toUInt32() >>> 0),
                    bone: a[1].toUInt32() >>> 0, prim: 0, name: '',
                    parent: 0, ctrl: 0, draw: 0, dyn: 0,
                    cen: [0, 0, 0], size: [0, 0, 0], rad: 0,
                    pos: [0, 0, 0], mat: [] };
        if (rec.geom) {
          var g = ptr(rec.geom);
          rec.prim = tlU32(g, 0x68) >>> 0;
          rec.parent = tlU32(g, 0x50) >>> 0;
          rec.ctrl = tlU32(g, 0x3c) >>> 0;
          try { rec.draw = g.add(0x58).readU16(); } catch (e1) { }
          try { rec.dyn = g.add(0x5a).readU16(); } catch (e2) { }
          try { rec.rad = g.add(0x4c).readFloat(); } catch (e3) { }
          for (var c = 0; c < 3; c++) {
            try { rec.cen[c] = g.add(0x30 + c * 4).readFloat(); } catch (e4) { }
            try { rec.size[c] = g.add(0x40 + c * 4).readFloat(); } catch (e5) { }
          }
          try {
            var np = tlU32(g, 0x6c) >>> 0;
            if (np) rec.name = ptr(np).readCString();
          } catch (e6) { }
          /* WHICH NINJA THIS BELONGS TO: the player's model at the moment it was attached. The
             engine identifies a character exactly this way -- 0x5c4a90 reads the name at geom+0x6c
             and the PrimId at geom+0x68 -- so the model is the identity. Without this every body
             was handed every captured item, and Hiro's clone carried Futo's hammer. */
          try {
            var pbA = p2PlayerBody();
            var pgA = pbA ? (tlU32(ptr(pbA), 4) >>> 0) : 0;
            rec.owner = pgA ? (tlU32(ptr(pgA), 0x68) >>> 0) : 0;
          } catch (e9) { rec.owner = 0; }
        }
        for (var i = 0; i < 3; i++) {
          try { rec.pos[i] = pos.add(i * 4).readFloat(); } catch (e7) { }
        }
        for (var m = 0; m < 9; m++) {
          try { rec.mat.push(mat.add(m * 4).readFloat()); } catch (e8) { }
        }
        (isMe ? p2MyAttaches : p2Attaches).push(rec);
        /* A DEDICATED BUCKET FOR THE HAT. The non-player list is capped and fills with samurai
           weapons, which is how Hiro's own sword was missed the first time -- a cap that drops the
           thing you are looking for reads as an answer. Anything hat-named is kept separately and
           logged the moment it happens, so no command has to be run at the right time. */
        try {
          var lowName = String(rec.name || '').toLowerCase();
          if (lowName.indexOf('hat') >= 0) {
            if (p2HatAttaches.length < 16) p2HatAttaches.push(rec);
            /* ⚠ THROTTLE THE LOG. The engine re-attaches the hat repeatedly through the put-on
               animation (16+ times in one session, several a second), and every log() is an IPC
               send to the launcher -- which is a stutter of our own making, exactly when the
               player is mid-animation. Log the first few and then stay quiet. */
            p2HatLogN = (p2HatLogN || 0) + 1;
            if (p2HatLogN <= 3 || (p2HatLogN % 50) === 0)
            log('p2 HAT ATTACH: ' + (isMe ? 'PLAYER' : 'obj 0x' + rec.self.toString(16)) +
                ' geom 0x' + rec.geom.toString(16) + ' prim ' + rec.prim +
                ' bone ' + rec.bone + ' "' + rec.name + '" offset ' +
                rec.pos.map(function (v) { return v.toFixed(2); }).join(',') +
                ' owner 0x' + (tlU32(ptr(rec.geom), 0x60) >>> 0).toString(16) +
                ' ctrl 0x' + rec.ctrl.toString(16));
          }
        } catch (eH) { }
      } catch (e) { }
    }});
  } catch (e) { log('p2: cannot watch AttachBaseGeomToBone: ' + e); }
  var p2Keep = [];        // the second player's allocations, kept for the agent's life               // caught at load by the CalcCenSize hook below -- no scanning
  var freeDonorBg = 0;              // likewise: a clonable prop, caught instead of searched for
  /* Bodies for other players: prims the level carries for exactly that, caught the same free way.
     Kept apart from solidWanted on purpose -- that list also REGISTERS collision, and a body is
     something to look at, not something to walk into. */
  var mpWantPrim = {}, mpPrimBg = {};
  /* How many props draw each prim, counted as the level builds. Free (the hook runs anyway) and it
     is the only honest way to pick a body prim -- a guessed one simply never gets caught. */
  var mpPrimSeen = {};
  var freeDonorBg = 0;              // likewise: a clonable prop, caught instead of searched for
  var calcSeen = 0, calcErr = 0, calcPrims = {};   // diagnostics for that hook
  /* Props the LEVEL EDITOR placed. Their collision is correct in the file -- each rides a prim the
     level's collision was compiled with, whose octree record now describes the placed mesh -- but
     that registration is baked against where the prop was AUTHORED. Moving the entity carries its
     mesh and leaves the registration behind, so a prop dropped far from its host's original spot
     draws and is walked through. Registering it in the main room's DYNAMIC tree, exactly as the
     baked platform is, makes it solid wherever it ended up. Measured at 0ms. */
  var solidWanted = {};             // prim -> 1, set by the studio at launch
  var solidCaught = {};             // prim -> [base geoms], caught by the CalcCenSize hook below
  var solidDone = {};               // prim -> how many of them are registered, per level load
  var solidReported = 0;            // the one-shot "what is still missing" line, per level load
  var solidTimed = 0;               // the one-shot "how long was the gap" line, per level load
  var spawnLevelAt = 0;             // when this level's player first appeared
  /* Catch the platform AS THE LEVEL BUILDS IT, instead of hunting for it afterwards.
     ZSTDOBJ::CalcCenSize (vtable slot 16 @ 0x50cf10) runs once per static prop during load to
     compute its centre/size from the prim, so our prop necessarily passes through it. Reading the
     PrimId there costs nothing and fixes both problems with the old approach:
       * no memory scan     -- the position scan still cost 4734ms (the vtable one cost 26146ms)
       * no 900ms delay     -- registration used to happen after the player had already fallen
                               through, which is why it only felt solid after a checkpoint restart */
  /* NOT NEEDED for a normal baked platform -- kept only as an opt-in fallback.
     A prop whose PrimId is swapped in the PRP gets STATIC collision from the level's own .oct, keyed
     per prim by the prim header's word7, which our platform has. Confirmed in game with this whole
     path disabled: the platform is solid on its own, so the level needs NO runtime call at all.
     The earlier "static collision does not engage for a re-meshed prop" conclusion was drawn while
     the platform was prim 14200 -- the tall slab-plus-wall whose bounding box SWALLOWED the spawn,
     which suppresses collision whatever the .oct says. Wrong cause, right symptom.
     The hook only arms when `platform_pos` is set, which it no longer is by default. */
  try {
    // Installed UNCONDITIONALLY. Gating it on platformPos here was wrong: platform_pos arrives later,
    // via dc_run_cmd at startup, so the check ran before it was ever set and the hook never attached.
    // The cost of leaving it on is one PrimId read per static prop during load.
    Interceptor.attach(dcva(0x50cf10), {
      onEnter: function () {
        try {
          calcSeen++;
          var zg = this.context.ecx;
          var bg = tlU32(zg, 4);
          if (!bg) return;
          var pid = tlU32(bg, 0x68);
          if (pid) calcPrims[pid] = (calcPrims[pid] || 0) + 1;
          /* ONE-SHOT: is object creation open DURING the load? (`p2 atload` arms it.) The whole
             duplicate chain works except the final handle lookup, and every attempt so far has
             been made after the level was finished. This one happens while it is still being
             built, on the engine's own load thread, with the prop going past as the source. */
          /* ⚠ RELATIVE, and >= not ==. calcSeen is CUMULATIVE across level loads, so an
             absolute target set after a couple of loads is already in the past and never fires --
             which is exactly what happened the first time this was armed. */
          if (globalThis.p2AtLoad && calcSeen >= globalThis.p2AtLoad) {
            var armed = globalThis.p2AtLoad;
            globalThis.p2AtLoad = 0;                 // disarm whatever happens
            try {
              var facL = tlU32(0x883ff8, 0) >>> 0;
              var lockL = facL ? ptr(facL).add(0x28).readU8() : -1;
              var gateL = ptr(0x883ffc).readU8();
              log('p2 atload: at CalcCenSize #' + armed + ' -- factory=0x' + facL.toString(16) +
                  ' lock=' + lockL + ' gate=' + gateL);
              var roomL = tlU32(bg, 0x60) >>> 0;     // the prop's own room
              if (!facL || !roomL) {
                log('p2 atload: no factory or no room yet -- nothing attempted');
              } else {
                var posL = Memory.alloc(12), dirL = Memory.alloc(12);
                MP_KEEP.push(posL, dirL);
                posL.writeFloat(tlF32(bg, 0x24)); posL.add(4).writeFloat(tlF32(bg, 0x28));
                posL.add(8).writeFloat(tlF32(bg, 0x2c));
                dirL.writeFloat(0); dirL.add(4).writeFloat(0); dirL.add(8).writeFloat(1);
                var nmL = Memory.allocUtf8String('P2AtLoad');
                MP_KEEP.push(nmL);
                var dupL = new NativeFunction(ptr(tlU32(zg, 0)).add(79 * 4).readPointer(),
                                              'pointer',
                                              ['pointer', 'pointer', 'pointer', 'pointer',
                                               'pointer', 'int'], 'thiscall');
                var outL = dupL(zg, ptr(roomL), posL, dirL, nmL, 1);
                log('p2 atload: DuplicateInit -> ' + outL +
                    (outL && !outL.isNull()
                       ? ('  geom 0x' + (tlU32(outL, 4) >>> 0).toString(16) +
                          '  THE HANDLE TABLE IS OPEN DURING LOAD')
                       : ''));
              }
            } catch (e) {
              log('p2 atload: threw ' + e + '  -- creation is closed at load time too');
            }
          }
          // EVERY geom drawn with a wanted prim, not just the first. A breakable barrel does not
          // get a prim of its own -- all six of the level's barrels draw prim 9206 -- so keeping one
          // geom per prim left the second barrel visible and un-hittable.
          if (solidWanted[pid]) {
            if (!solidCaught[pid]) solidCaught[pid] = [];
            if (solidCaught[pid].indexOf(bg) < 0) solidCaught[pid].push(bg);
            // NOT from inside this hook. Registering here -- on the engine's own load thread,
            // while the room is still being built -- took the game down on the way into the
            // level. The ticker below does it from our own timer instead, and the log says it
            // has the ground solid 0ms after the player appears anyway.
            solidFastArm();
          }
          /* A FREE DONOR for the clone path. Same test tlFindDonor applies -- in a room, has a
             PrimId, is in a draw list -- but applied to a prop that is going past anyway, so no
             memory has to be searched later. Cleared per level load with the rest. */
          if (!freeDonorBg) {
            try {
              var fpar = ptr(tlU32(bg, 0x50) || 0);
              if (!fpar.isNull()) {
                var froom = ptr(tlU32(fpar, 0x60) || 0);
                if (!froom.isNull() && tlU32(froom, 0) === TL_VT_ROOM &&
                    tlU32(bg, 0x68) && (tlU32(bg, 0x58) & 0xffff)) {
                  freeDonorBg = bg;
                  log('donor: caught prim ' + tlU32(bg, 0x68) + ' at load (no scan needed)');
                }
              }
            } catch (e) { }
          }
          if (pid) mpPrimSeen[pid] = (mpPrimSeen[pid] || 0) + 1;
          if (mpWantPrim[pid]) {
            // EVERY geom drawing a wanted prim, not just the first: a level's props share prims
            // (all six of C01's barrels draw one), so one prim can carry a body per player.
            if (!mpPrimBg[pid]) mpPrimBg[pid] = [];
            if (mpPrimBg[pid].indexOf(bg) < 0) {
              mpPrimBg[pid].push(bg);
              log('mp body: caught prim ' + pid + ' #' + mpPrimBg[pid].length +
                  ' at load (bg=0x' + bg.toString(16) + ')');
            }
          }
          /* A FREE DONOR for the clone path. Same test tlFindDonor applies -- in a room, has a
             PrimId, is in a draw list -- but applied to a prop that is going past anyway, so no
             memory has to be searched later. Cleared per level load with the rest. */
          if (!freeDonorBg) {
            try {
              var fpar = ptr(tlU32(bg, 0x50) || 0);
              if (!fpar.isNull()) {
                var froom = ptr(tlU32(fpar, 0x60) || 0);
                if (!froom.isNull() && tlU32(froom, 0) === TL_VT_ROOM &&
                    tlU32(bg, 0x68) && (tlU32(bg, 0x58) & 0xffff)) {
                  freeDonorBg = bg;
                  log('donor: caught prim ' + tlU32(bg, 0x68) + ' at load (no scan needed)');
                }
              }
            } catch (e) { }
          }
          if (pid === platformPrim && !platformBg) {      // cleared per level load, so this re-arms
            platformBg = bg;
            log('solidify: caught platform prim ' + pid + ' bg=0x' + bg.toString(16) +
                ' after ' + calcSeen + ' CalcCenSize calls');
          }
        } catch (e) { if (!calcErr) { calcErr = 1; log('solidify hook threw: ' + e); } }
      }
    });
  } catch (e) { }
  /* REGISTER IT BEFORE HE CAN FALL.
     The 250ms watcher below registers whatever the load caught, which left the player up to a
     quarter of a second standing on nothing: he falls, the terrain is registered, and the engine
     pushes him back out -- a jump into the air a moment after the level appears. The geoms are
     already in hand (the CalcCenSize hook catches them during the load, before the player exists),
     so this only closes the gap: every 25ms until there is nothing left to register, and never for
     longer than a few seconds. solidifyGeom is the same guarded call the watcher makes -- it
     returns false while the main room is not ready, and is simply retried. */
  var solidFastTimer = null, solidFastUntil = 0;
  function solidFastArm() {
    solidFastUntil = Date.now() + 5000;
    if (solidFastTimer) return;
    solidFastTimer = setInterval(function () {
      var left = 0;
      try {
        for (var sp in solidCaught) {
          var gs = solidCaught[sp], n = solidDone[sp] || 0;
          while (n < gs.length && solidifyGeom(gs[n], sp)) n++;
          solidDone[sp] = n;
          left += gs.length - n;
        }
      } catch (e) { left = 0; }
      if (!left || Date.now() > solidFastUntil) {
        clearInterval(solidFastTimer); solidFastTimer = null;
      }
    }, 25);
  }
  /* Why this runtime call still exists.
     The prop itself is fully file-based -- mesh, position, visibility, and its own .oct collision
     record (verified correct: bbox and object entry both right). What does NOT happen is STATIC
     collision: the level's collision tree is compiled offline against the props as authored, so
     re-pointing a prop at a different mesh never enters the new geometry into it. Proven by
     elimination -- unmoved, bbox clear of the spawn, correct record, still not solid.
     AddDynamicGeom registers it in the room's dynamic tree instead and measures 0ms, so the cost is
     nil; the earlier 10s freeze was a 26-second memory scan, not this call. Removing it for good
     means rebuilding the level's .oct collision tree. */
  var customLevelPending = false;   // retired: the platform is baked into the level file
  /* Make a BAKED prop solid.
     Everything else about the file prop is already right -- it renders, it sits at the authored
     position, its bounds come out of the prim (cen 0,320,0 size 2500,320,2500) and prim 14200 has
     collision data (word7=0x3dfd5). What is missing is that the level's .oct octree is COMPILED
     OFFLINE: it still describes the prop that used to occupy this slot, so nothing in the static
     collision world matches the new mesh.
     Rather than rebuild the octree, register the existing object into the main room's DYNAMIC tree --
     the proven dyn_collision2 path. This is NOT a spawn: no clone, no DuplicateInit, no new geometry,
     so it costs one call and none of the multi-second freeze the runtime spawn caused. */
  /* Find the baked platform BY POSITION, not by vtable.
     Measured: the vtable scan cost 26146ms while the engine's own AddDynamicGeom cost 0ms -- the
     whole "10 second freeze after loading" was this lookup, not the collision work. A 4-byte vtable
     value occurs all over 400MB of heap, so that scan can never exit early; the prop's three
     position floats are a 12-byte pattern that is effectively unique, so the scan stops almost
     immediately. Same result, no freeze.
     Position comes from the bake (Tools/bake_platform.py prints it, and it is persisted as
     `platform_pos`), so the console always knows exactly what to look for. */
  function tlFindByPos(x, y, z, prim) {
    var pat = '';
    var vals = [x, y, z];
    for (var b = 0; b < 3; b++) {
      var by = new Uint8Array(new Float32Array([vals[b]]).buffer);
      for (var k = 0; k < 4; k++) pat += (pat ? ' ' : '') + ('0' + by[k].toString(16)).slice(-2);
    }
    var ranges = Process.enumerateRanges('rw-'), scanned = 0;
    for (var i = 0; i < ranges.length; i++) {
      var r = ranges[i]; if (r.size > 0x4000000) continue;
      scanned += r.size; if (scanned > 0x18000000) break;
      var ms; try { ms = Memory.scanSync(r.base, r.size, pat); } catch (e) { continue; }
      for (var j = 0; j < ms.length; j++) {
        var bg = ms[j].address.sub(0x24);                  // the floats live at bg+0x24
        var zg = tlU32(bg, 0x60);
        if (!zg || tlU32(zg, 4) !== bg.toUInt32()) continue;
        if (prim && tlU32(bg, 0x68) !== prim) continue;
        return bg.toUInt32();
      }
    }
    return 0;
  }
  function tlFindByPrim(prim) {
    var pat = worldPat();
    var ranges = Process.enumerateRanges('rw-'), scanned = 0;
    for (var i = 0; i < ranges.length; i++) {
      var r = ranges[i]; if (r.size > 0x4000000) continue;
      scanned += r.size; if (scanned > 0x18000000) break;
      var ms; try { ms = Memory.scanSync(r.base, r.size, pat); } catch (e) { continue; }
      for (var j = 0; j < ms.length; j++) {
        var zg = ms[j].address, bg = tlU32(zg, 4);
        if (!bg || tlU32(bg, 0x60) !== zg.toUInt32()) continue;
        if (tlU32(bg, 0x68) === prim) return bg;
      }
    }
    return 0;
  }
  /* Register one already-caught base geom on the main room's dynamic tree. No scanning: the geom
     came from the CalcCenSize hook during load, so this is the registration cost only. */
  function solidifyGeom(bg, prim) {
    try {
      var g = tlU32(0x863810, 0), p1 = tlU32(g, 0xa8), mainRoom = tlU32(p1, 0x98);
      var mr = ptr(mainRoom || 0);
      if (mr.isNull() || !bg) return false;         // level still loading -- the caller retries
      /* NOT DURING THE LOAD. +0x64 == 0 means the room's dynamic trees are not built yet, which
         means the level is still coming up -- not that we should build them. Doing that on a room
         mid-load killed the copy ~40ms later, and only sometimes: it depends on exactly when the
         geom goes past (4797 CalcCenSize calls in a copy that loaded straight away, 5266 in one
         that sat in the menu first -- the one that died). The caller retries every tick.
         ⚠ The room's trees are the ONLY thing to wait for. Also waiting for a live player (which
         this did briefly) defeats the point of registering early: the ground is made solid BEFORE
         the player exists so that he never stands on nothing, and with that guard he fell through
         the floor. */
      if (tlU32(mr, 0x64) === 0) return false;
      new NativeFunction(ptr(TL_ADD_DYN), 'pointer', ['pointer', 'pointer'], 'thiscall')(mr, ptr(bg));
      log('solidify: placed prop prim ' + prim + ' registered');
      return true;
    } catch (e) { log('solidify: prim ' + prim + ' failed ' + e); return false; }
  }

  function solidifyBakedProp(prim) {
    try {
      var g = tlU32(0x863810, 0), p1 = tlU32(g, 0xa8), mainRoom = tlU32(p1, 0x98);
      var mr = ptr(mainRoom || 0);
      if (mr.isNull()) return false;              // level still loading -- the caller retries
      if (tlU32(mr, 0x64) === 0) return false;     // see the note below
      // Time the two halves separately: the full-memory scan that finds the prop, and the engine's
      // own collision registration. They need opposite fixes, so guessing which one costs the 5-10s
      // freeze would be a coin flip.
      var t0 = Date.now();
      // No platformPos means "do not touch it" -- the fallback vtable scan costs 26 SECONDS, so it
      // must never run implicitly. Clearing platform_pos is also how we test pure FILE collision.
      var bg = platformBg;                       // caught during load: free
      if (!bg) {
        if (!platformPos) { log('solidify: no platformBg and no platform_pos'); return false; }
        bg = tlFindByPos(platformPos[0], platformPos[1], platformPos[2], prim);
      }
      var tScan = Date.now() - t0;
      if (!bg) {
        pushLine('level: prim ' + prim + ' not found (scan ' + tScan + 'ms)');
        log('solidify: prim ' + prim + ' NOT FOUND after ' + tScan + 'ms at ' + platformPos);
        return false;
      }
      var found = { bg: bg };
      /* NOT DURING THE LOAD. +0x64 == 0 means the room's dynamic trees are not built yet, which
         means the level is still coming up -- not that we should build them. Doing that on a room
         mid-load killed the copy ~40ms later, and only sometimes: it depends on exactly when the
         geom goes past (4797 CalcCenSize calls in a copy that loaded straight away, 5266 in one
         that sat in the menu first -- the one that died). The caller retries every tick.
         ⚠ The room's trees are the ONLY thing to wait for. Also waiting for a live player (which
         this did briefly) defeats the point of registering early: the ground is made solid BEFORE
         the player exists so that he never stands on nothing, and with that guard he fell through
         the floor. */
      if (tlU32(mr, 0x64) === 0) return false;
      var t1 = Date.now();
      new NativeFunction(ptr(TL_ADD_DYN), 'pointer', ['pointer', 'pointer'], 'thiscall')(mr, ptr(found.bg));
      var tAdd = Date.now() - t1;
      pushLine('level: platform solid (scan ' + tScan + 'ms, register ' + tAdd + 'ms)');
      /* WHAT got made solid, and does it cover the player? "fell frouh again" came with solidify
         reporting success, so the question is not whether something was registered but whether it
         is the ground under your feet: the saved platform_pos is a single spot, and a spawn 2600
         units away from it stands on nothing. Printing the geom's own position and extents makes
         the next fall self-explanatory instead of a mystery. */
      try {
        var sp2 = [tlF32(found.bg, 0x24), tlF32(found.bg, 0x28), tlF32(found.bg, 0x2c)];
        var sz2 = [tlF32(found.bg, 0x40), tlF32(found.bg, 0x44), tlF32(found.bg, 0x48)];
        var me2 = worldPlayerPos();
        var covers = me2 ? (Math.abs(me2[0] - sp2[0]) <= sz2[0] + 50 &&
                            Math.abs(me2[2] - sp2[2]) <= sz2[2] + 50) : null;
        log('solidify: scan=' + tScan + 'ms addDynamicGeom=' + tAdd + 'ms prim=' + prim +
            ' at ' + sp2.map(Math.round) + ' half-extents ' + sz2.map(Math.round) +
            (me2 ? '  player at ' + me2.map(Math.round) +
                   ' -> ' + (covers ? 'COVERED' : 'NOT over this geom') : '  (no player yet)'));
      } catch (e) {
        log('solidify: scan=' + tScan + 'ms addDynamicGeom=' + tAdd + 'ms prim=' + prim);
      }
      return true;
    } catch (e) { pushLine('level: solidify failed ' + e); return false; }
  }
  var pendingCheckpoint = false;   // fire ReloadCheckpointFn from the render thread
  var pendingBeam = null;          // {zg, pos}: move an actor, from the render thread
  /* Bodies for other players: actors to be put somewhere, every frame. The agent fills this and the
     per-frame tick below makes the calls -- the call must be on the game's thread, and the hunt for
     actors must NOT be (it sweeps hundreds of MB). */
  var mpBeamQueue = [], mpActQueue = [], mpDressQueue = [], mpPeaced = 0;
  var mpAnimQueue = [], mpAnimSaid = {};
  var mpActorCache = null, mpActorSweptAt = 0;
  /* ⚠ Allocated ONCE and kept for the life of the script. A frida allocation is owned by frida's
     GC, so allocating per frame and handing the pointer to the engine is the lifetime bug that
     crashed the second-player work -- here it killed the game half a second after the first body
     appeared. */
  var MP_KEEP = [];
  var mpBeamPos = Memory.alloc(12), mpBeamDir = Memory.alloc(12);
  MP_KEEP.push(mpBeamPos, mpBeamDir);
  mpBeamDir.writeFloat(0.0); mpBeamDir.add(4).writeFloat(0.0); mpBeamDir.add(8).writeFloat(1.0);
  var mpBeamLast = 0;
  /* WHERE EACH BODY IS HEADED, and how it gets there.

     The body used to be beamed straight onto the position it was last told about, four times a
     second ("other players also has too change position more smoothly as close as possible too the
     player" -- it teleported in visible steps). Snapshots arrive 20x a second, so the steps were
     not even the network's fault: both the agent and this drain threw positions away.

     Now the agent only says WHERE a body belongs and this runs every frame, on the game thread,
     closing a fraction of the remaining gap. The fraction is time-based, so the glide looks the
     same at 30 and at 60 fps, and the current position is READ BACK from the actor rather than
     remembered -- gravity, a push or the AI nudging the body is then corrected instead of fought.
  */
  var mpTargets = {};               // actor pointer (string) -> {tgt:[x,y,z], at, last}
  function mpTargetsAny() { for (var _k in mpTargets) { return true; } return false; }
  var MP_TAU = 30;                  // ms: the gap closes ~95% in three of these
  /* ⚠ 4000, not 1000. Smoothing is scale-free -- it closes a FRACTION of the gap per frame, so a
     big gap is crossed quickly anyway -- and the ordinary running gap turned out to be far bigger
     than the first guess: measured over 400 status lines, median 367 units, p90 1128, max 1819.
     At 1000 about one update in ten was therefore an instant jump instead of a glide, which is
     "when you get semi close too the other player you teleport next too them". Only a real warp
     (a respawn, a level change, a park) clears 4000. */
  var MP_SNAP = 4000;
  var MP_EPS = 1.0;                 // units: closer than this needs no engine call at all
  var MP_STEP = 400;                // units: the most a body may move in one frame
  /* WALK THE BODY, now that it is a tengu.
     The samurai ignored every one of 122 walk orders because its combat goal outranked them. A
     tengu has no combat goal and its script is left running, so the engine's own locomotion is
     available again -- and that is what makes the motion smooth ("the other players movement is a
     bit choppy ... smooth it out too look like the player") and what plays the walk and run
     animations she is missing. Placement stays for jumps too big to walk. */
  var MP_WALK = true;
  var MP_ORDER = 5;                 // keep the final target close to the player's position
  var MP_ORDER_MS = 50;             // position packets arrive at 20 Hz
  /* GAIT, FACING AND STANDING STILL -- the three things the plain move order cannot express.

     ZActor::MoveToPosition (slot 338) takes a point and a direction and nothing else, so the gait
     was always the task's default and stopping was expressed by sending nothing at all. The
     prototype supplies the rest, in two places:

       * the SCRIPT's own vtable, at slots every script class agrees on (ZSoldier, ZSamurai,
         ZTengu and ZWanderingTengu all carry these, the tengu merely overriding the first):
             slot 26  CPPScript::ZSoldier::StartIdleGoal()
             slot 34  CPPScript::ZSoldier::StartMovetoGoal(float (&)[3], MoveSet::EMoveSet)
       * and the TASK the body is actually on, whose fields come from the struct dump (below).

     MoveSet::EMoveSet, read with Tools/proto_enums.py:
         eRUN 0   eWALK 1   eSPRINT 2   eSNEAK 3   eBEAM 4   eRELAXED 5   ...   eBLINDED 26 */
  var MP_SC_IDLE = 26, MP_SC_MOVE = 34;
  var MS_RUN = 0, MS_WALK = 1, MS_SPRINT = 2;
  /* ⚠ OFF BY DEFAULT, on evidence. With the goal path on, one copy's body issued ONE order
     ("1 walk orders ... last result goal 1") and then stood still at a fixed actorPos, while the
     copy that fell back to ZActor::MoveToPosition issued 267 orders and visibly followed. So
     StartMovetoGoal (slot 34) does not move a placed ZSoldier body the way the plain actor move
     does -- it is the gait lever, not a movement lever. `bodygait on` re-enables it for testing. */
  var MP_GAIT = false;              // order movement through the script's goal, with a moveset
  var MP_IDLE_MODE = 'goal';        // on stop: 'goal' StartIdleGoal | 'anim' stop the clips | 'off'
  var MP_STOP = 18;                 // units/sec: below this the player is standing still
  var MP_WALK_MAX = 230;            // ... and the gait boundaries above it
  var MP_RUN_MAX = 430;
  /* 🏆 THE GAIT IS THE DISTANCE TO THE GOAL. The author, watching a body spawn: "it ran pretty fast too
     its position then walked slowly" -- a far goal makes the engine RUN, a near one makes it walk.
     Our orders always named the remote player's exact position, so the goal was always ~0 away and
     the body could only ever walk, whatever moveset we wrote on the task. (A previous session had
     a speed-based lead and removed it for overshooting -- the lead was the gait control all along;
     what it lacked was a stop handler, which exists now.)
     So the destination is led ALONG THE DIRECTION OF TRAVEL by what the player is actually doing:
     lead = speed * MP_LEAD_S, capped, and zero when they are standing still. */
  /* ⚠ DEFAULT 0. Once the driver measured the speed itself, the author reported both bodies running
     when she ran -- so the moveset on the task IS working and a lead is not needed. A lead would
     now only make the body overshoot (which is why a previous session removed it). Kept as a
     live knob for the case where a gait still looks wrong: `bodygait lead 0.5`. */
  var MP_LEAD_S = 0;                // seconds of travel to lead the destination by (0 = off)
  var MP_LEAD_MAX = 900;            // units: never lead further than this
  var MP_STILL_MS = 120;            // hold still this long before idling (no flapping at the edge)
  var MP_IDLE_DRIFT = 60;           // units an idling body may drift before it is walked back
  var mpGaitStat = { walk: 0, run: 0, sprint: 0, idle: 0, goal: 0, anim: 0, fail: 0, last: '',
                     task: '' };
  /* THE TWO TASKS DO NOT SHARE THEIR LAYOUT, which is why writing m_bRush "changed nothing".
     The live tengu reports ZMoveToWaitTask at ZSoldier+0xe8, not ZMovetoGoal, and the prototype
     struct dump shows how little they have in common past the ZTask base:

         CPPScript::ZMoveToWaitTask (68 bytes)      CPPScript::ZMovetoGoal (60 bytes)
             +0x10 m_bRush                              +0x10 m_bRush
             +0x14 m_eMovetype   <- THE MOVESET         +0x14 m_vPos
             +0x18 m_fPitch                             +0x20 m_vDir
             +0x1c m_vTargetPos                         +0x2c m_eMoveSet
             +0x28 m_bUseEndDir                         +0x34 m_Moveset
             +0x2c m_vEndDir     <- THE FACING
             +0x38 m_bJustWait

     So +0x20 is the FACING on one and the middle of the DESTINATION on the other: the offsets
     have to be chosen by the task's own RTTI name, never written blind. */
  var MP_TASKS = {
    zmovetowaittask: { rush: 0x10, moveset: 0x14, pos: 0x1c, useEndDir: 0x28, endDir: 0x2c,
                       justWait: 0x38 },
    zmovetogoal: { rush: 0x10, pos: 0x14, dir: 0x20, moveset: 0x2c }
  };
  var mpOrderStat = { n: 0, bad: 0, last: 0, said: 0 };
  var mpGeomSaid = 0;
  var mpRelink = { n: 0, after: 0, said: 0 };
  var mpCen = { n: 0, err: null };
  var mpDynWhy = 0;
  var mpBeamStat = { n: 0, us: 0, said: 0 };
  /* DID THE ENGINE DO AS IT WAS TOLD? MoveToMatPos may resolve a position against collision or
     the ground, so the body can end up somewhere other than the point asked for. Without this it
     is guesswork whether a body that trails its player is the smoothing being too slow or the
     engine refusing the move -- so every call compares what was asked with what resulted, and
     `bodyanim why` prints it. */
  var mpMiss = {};                  // body -> {calls, refused, worst, stuck, last:[...]}
  function mpMissOf(k) {
    return mpMiss[k] || (mpMiss[k] = { calls: 0, refused: 0, worst: 0, stuck: 0, last: [] });
  }
  /* KEEP A BODY IN THE WORLD, every frame.

     "other player shows up when they try too hit you" is the whole diagnosis: the engine CULLS a
     soldier that is far from the local player, with a puff of smoke on the way out ("a disapear
     shadow cloud fx on the ground") -- and the only thing that ever brought the body close enough
     to be drawn again was its own AI charging her. A body standing where a remote player is, half
     a level away, is exactly what the culler is for.

     CPPScript::ZSoldier, from the prototype:
         +0x45  m_bCulled                  +0xf8  m_pHibernate
         +0x11c m_iHibernateRefCount       +0x120 m_bFreezeDuringHibernate
         +0x158 m_vStartPos (3 floats)     +0x170 m_bAtRubberBandLimit
         +0x174 m_fRubberBandLength

     The leash matters as much as the cull: a soldier is rubber-banded to m_vStartPos, so dragging
     one across the level has something pulling back the whole way -- which is a far better
     explanation of the jitter than any of my earlier guesses. So the leash is made enormous AND
     its anchor is moved to where we are putting the body, which leaves nothing to pull against.
     All plain field writes: no engine calls, safe from this thread. */
  function mpHold(k, where) {
    var sc = mpBodyScript(k);
    if (!sc) return 0;
    try {
      var p = ptr(sc);
      p.add(0x45).writeU8(0);                    // m_bCulled: stay in the world
      p.add(0x11c).writeS32(0);                  // m_iHibernateRefCount: nothing is hibernating it
      p.add(0x120).writeU8(0);                   // m_bFreezeDuringHibernate
      p.add(0x170).writeU8(0);                   // m_bAtRubberBandLimit: not at its leash
      p.add(0x174).writeFloat(1.0e9);            // m_fRubberBandLength: no leash worth speaking of
      /* "somtimes when i hit the other player it tries too block, i dont want it too block or
         take dammage" -- ZSamurai carries both, right after the soldier fields it derives:
             +0x119 m_bInvulnerable   +0x17c m_bBlocking   +0x180 m_tBlockPenaltyTime
         Written every frame like the rest, because the script puts them back. */
      p.add(0x119).writeU8(1);                   // m_bInvulnerable: takes no damage
      p.add(0x17c).writeU8(0);                   // m_bBlocking: never raises a guard
      p.add(0x180).writeU32(0);                  // and no block penalty timer running
      if (where) {                               // and its "home" is where it is meant to be
        p.add(0x158).writeFloat(where[0]);
        p.add(0x15c).writeFloat(where[1]);
        p.add(0x160).writeFloat(where[2]);
      }
      return 1;
    } catch (e) { return 0; }
  }

  /* ANIMATE A BODY THAT HAS NO AI, BY NAME.

     With its script gone the body freezes mid-stance ("other player is just in a block pose"), so
     the animation has to be chosen by us. Two slots make that exact rather than a guess:

         383  ZActor::GetAnimOffset(const char* name) -> index
         384  ZActor::GetAnimHeader(index)            -> Animation::Header*
         100  ZActor::ActivateAnimSegment(header, loop, ...)

     and the clip names come out of the level's own .ANM (13.6 MB, 362 /Movement/ clips):
     /Movement/Stand/Normal, /Movement/Walk/Forward, /Movement/Run/Forward. The level authors this
     body's animation set as the NINJA one, so those resolve to ninja clips.
     Which one plays is decided by how fast the body is actually travelling, so a remote player who
     runs looks like they are running without a single byte being sent about it. */
  /* ⚠ THE REAL NAMES, READ OUT OF THE LEVEL'S OWN .ANM -- MP_CLIP_NAMES_FROM_ANM.

     The previous spelling here was invented (`anim:Movement/Ninja/Stand#stand_idle` and friends)
     on the conclusion that the generic paths "are not in that collection". They ARE: C01's
     .ANM stores 790 clip names in plain text and these four appear verbatim. The invented ones
     resolve to nothing, which is why the body kept the slow stroll its tengu task had chosen --
     "the second player is still tengu that has only slow walk speed and slow walk animation".

     The same collection holds the rest of the player's repertoire, which is what makes a dressed
     body able to act like a player at all: 321 /Movement, 89 /CloseCombat, 43 /Damage, 37
     /Special_moves and 31 /KujiMagic (/KujiMagic/KujiFireball, KujiShield, KujiIceStorm,
     KujiPossess ... the special abilities). `bodyclip <name>` plays any of them.

     Names are verified against the shipped .ANM by Tools/test_body_gait.py, so an invented one
     cannot creep back in. */
  var MP_CLIPS = ['/Movement/Stand/Normal',      // 0  standing still
                  '/Movement/Walk/Forward',      // 1  MS_WALK
                  '/Movement/Run/Forward',       // 2  MS_RUN
                  '/Movement/Sprint/Forward'];   // 3  MS_SPRINT
  var mpClipNames = null;
  var mpClipIdx = {};                 // body -> one index per MP_CLIPS entry, -1 when unknown
  var MP_CLIP_RETRY_MS = 10000;
  function mpClipFor(k, zgp, speed) {
    try {
      if (!mpClipNames) {
        mpClipNames = MP_CLIPS.map(function (n) { return Memory.allocAnsiString(n); });
        mpClipNames.forEach(function (p) { MP_KEEP.push(p); });
      }
      var vt = ptr(worldU32(zgp, 0));
      var have = mpClipIdx[k];
      /* A level can expose its actor before the animation variation buffer is ready. A failed
         prewarm must not permanently pin this body to its authored slow-walk pose. Retry misses
         occasionally; successful lookups remain cached for the life of the body. */
      if (have === undefined || (have[0] < 0 &&
          Date.now() - (mpClipIdx[k + ':retryAt'] || 0) >= MP_CLIP_RETRY_MS)) {
        mpClipIdx[k + ':retryAt'] = Date.now();
        var byName = new NativeFunction(vt.add(383 * 4).readPointer(), 'uint',
                                        ['pointer', 'pointer'], 'thiscall');
        var probes = [];
        have = mpClipNames.map(function (p, i) {
          var idx = -1;
          try { idx = byName(zgp, p) >>> 0; } catch (e) { }
          probes.push(MP_CLIPS[i].split('/').pop() + '=' + idx);
          /* 0 and 0xffffffff both mean "this collection has no such clip": the return is an
             offset into the actor's own animation table, and the table does not start with a
             clip we asked for. */
          return (idx === 0 || idx === 0xffffffff) ? -1 : idx;
        });
        mpClipIdx[k] = have;
        /* If every name resolved to the SAME index, the resolver is not answering -- driving
           locomotion with one clip under four names is the slow-walk bug all over again. */
        var distinct = {};
        have.forEach(function (v) { if (v >= 0) distinct[v] = 1; });
        if (have.filter(function (v) { return v >= 0; }).length > 1 &&
            Object.keys(distinct).length < 2) {
          have = MP_CLIPS.map(function () { return -1; });
          mpClipIdx[k] = have;
        }
        log('multiplayer: body ' + k + ' clips [' + probes.join(' ') + ']' +
            (have[0] < 0 ? ' -- stand did not resolve; will retry' : ''));
      }
      if (!have) return;
      /* WHICH ONE: the same gait thresholds the move orders use, so the animation and the
         ordered moveset can never disagree about what the remote player is doing. */
      var g = speed < MP_STOP ? -1
            : (speed < MP_WALK_MAX ? MS_WALK : (speed < MP_RUN_MAX ? MS_RUN : MS_SPRINT));
      var want = (g < 0) ? 0 : (g === MS_WALK ? 1 : (g === MS_RUN ? 2 : 3));
      if (have[want] === undefined || have[want] < 0) want = 0;   // fall back to standing
      if (have[want] === undefined || have[want] < 0) return;
      /* ⚠ RE-ISSUE IT. "the animation stops working after a few seconds": the int argument I am
         passing as "loop" plainly is not one, so the clip plays out and the body freezes again.
         Rather than guess at the flag, the clip is simply started again before it can run out. */
      var now2 = Date.now();
      if (mpClipIdx[k + ':on'] === want && now2 - (mpClipIdx[k + ':at'] || 0) < 1200) return;
      mpClipIdx[k + ':on'] = want;
      mpClipIdx[k + ':at'] = now2;
      var gh = new NativeFunction(vt.add(384 * 4).readPointer(), 'pointer',
                                  ['pointer', 'uint'], 'thiscall');
      var hdr = gh(zgp, have[want] >>> 0);
      if (hdr.isNull()) return;
      new NativeFunction(vt.add(100 * 4).readPointer(), 'pointer',
                         ['pointer', 'pointer', 'int', 'float', 'float', 'float'],
                         'thiscall')(zgp, hdr, 1, 0.0, 1.0, 0.0);
    } catch (e) { }
  }

  /* AND THE GLOBAL BLOCK CHANCE, once. closecombat.fBlockRatio (+0xfc, default 0.2) is what
     decides whether a close-combat attack gets blocked at all; a body that never blocks is one
     less thing that looks wrong when she hits it. Global to close combat, which in a session level
     whose only enemy IS the body is exactly the intent -- the same reasoning the `peace` command
     already uses for the attack interval. */
  /* NO "PRESS SPACE" PROMPT ON A REMOTE PLAYER -- using the mechanism that already works.

     The author: "i belive we have manged too remove the talk function spesificly when we made the level
     editor". Right, and it is shipped as `world prompts on|off`: ZUseActionDisplay (vtable
     0x7a15bc) is the HUD prompt, slot 1 at 0x658e10 is what raises it, and stubbing that removes
     it while the rest of the HUD stays. It was found by elimination after ZTenguTalk turned out to
     be the wrong system -- which is also why switching the Talk_Icon ENTITIES off in the level did
     nothing: the prompt is HUD code, not level content.

     A session applies it by itself, because a body that can be talked to is not a remote player. */
  /* AND THE TENGU'S OWN TEXT DISPLAY, which is the "!" and the conversation.

     The press-space stub is the USE prompt (ZUseActionDisplay) and it was not enough -- The author still
     saw the "!" and could still talk. The right class is `ZDisplayTenguText`, found by listing
     retail's RTTI names rather than guessing at level entities, and it is safe to reach by slot:
     the prototype's table has 36 slots and retail's at 0x7a82ec has 36 as well.

     ⚠ That check matters. `ZTenguTalk` has 72 slots in the prototype and 36 in retail, so calling
     a slot number on THAT class would have run something unrelated -- a crash, not a fix.

     Its two live methods are TimeUpdate (slot 24, what keeps the text on screen each tick) and
     Command (slot 26, what acts on it), and both are stubbed through the same early-out tool that
     cracked the press-space prompt. */
  var MP_TENGU_TEXT_VT = 0x7a82ec;
  var mpTenguTextDone = 0;
  function mpNoTenguText() {
    if (mpTenguTextDone) return;
    try {
      var vt = ptr(dcva(MP_TENGU_TEXT_VT));
      var done = [];
      [24, 26].forEach(function (slot) {
        try {
          var fn = vt.add(slot * 4).readPointer();
          var va = fn.sub(Process.findModuleByName('ninja.exe').base).toUInt32() + 0x400000;
          if (worldStubSet(va, true)) done.push('slot ' + slot + ' @0x' + va.toString(16));
        } catch (e) { }
      });
      if (done.length) {
        mpTenguTextDone = 1;
        log('multiplayer: ZDisplayTenguText stubbed (' + done.join(', ') +
            ') -- no "!" and nothing to talk to');
      }
    } catch (e) { log('multiplayer: could not stub the tengu text: ' + e); }
  }
  var mpPromptDone = 0;
  function mpNoPrompt() {
    /* ⚠ The ZDisplayTenguText stub is NOT called any more. The author: "i want it too be possible too
       ahve tengus on the level even tho we have used tengu too make other players so make sure
       its compatiable" -- stubbing that class silences EVERY tengu's text, and blanking all the
       Talk_Icon prims removes the "!" from every NPC. A remote player must be dealt with as one
       entity, not by disabling a feature of the game. mpNoTenguText stays for reference only. */
    if (mpPromptDone) return;
    try {
      if (worldStubSet(0x658e10, true)) {
        mpPromptDone = 1;
        log('multiplayer: the "press space" prompt is stubbed (ZUseActionDisplay slot 1) -- a body '
            + 'is not something to talk to');
      }
    } catch (e) { }
  }
  var mpNoBlockDone = 0;
  function mpNoBlock() {
    if (mpNoBlockDone) return;
    try {
      if (!tuneFind()) return;
      tuneAll.forEach(function (b) {
        try { ptr(b + 0xfc).writeFloat(0.0); } catch (e) { }
      });
      mpNoBlockDone = 1;
      log('multiplayer: closecombat.fBlockRatio zeroed on ' + tuneAll.length + ' instance(s)');
    } catch (e) { }
  }

  /* MAKE THE BODY A DYNAMIC GEOM -- the vase's secret, and the answer to "why didnt the vase
     disapear when that moved?".

     The log settled it: the body's geom reads `draw=31 roomNr=2772 dynId=0x0`. It has a draw entry
     and it is chained into room 2772 as ordinary room content -- but it is NOT in the room's
     DYNAMIC quadtree. Move room-chained content out of its room and the renderer stops considering
     it, which is exactly "the second i move a player it disapears". The vase and the two solid
     tables never had that problem because dyn_collision2 registered them as dynamic geoms, in the
     very structure the player and the renderer query wherever the thing happens to be.

     dynId being 0 is also what makes this safe to call: there is nothing already registered to
     double up. The call pair and its debug asserts are the proven ones from the two-tables work
     (TL_ADD_DYN / TL_ASSERTS), and it needs the room's tree built first (room+0x64). */
  /* ⚠ OFF. The call finally worked (ret non-null, roomHasContainer=1, a real tree) and the body
     got WORSE: "both of the players disapears now before hitting", where the build before it had
     the model showing while moving. An actor is already chained into its room, so adding it to the
     dynamic quadtree as well gives it two memberships, and the renderer evidently will not have
     that. The vase could be registered because it was a fresh clone that belonged to nothing.
     Kept, because it is the right call for a geom we create ourselves. */
  var MP_DYNAMIC = false;
  var mpDyn = {};
  function mpMakeDynamic(k, zgp) {
    if (!MP_DYNAMIC || mpDyn[k]) return;
    try {
      var bg = worldU32(zgp, 4) >>> 0;
      if (!bg) return;
      if ((worldU32(ptr(bg), 0x64) >>> 0) !== 0) { mpDyn[k] = 'already dynamic'; return; }
      var g = tlU32(0x863810, 0), p1 = g ? tlU32(g, 0xa8) : 0;
      var mr = p1 ? tlU32(p1, 0x98) : 0;
      if (!mr || tlU32(mr, 0x64) === 0) {
        if (!mpDynWhy || Date.now() - mpDynWhy > 10000) {
          mpDynWhy = Date.now();
          log('multiplayer: no dynamic quadtree to register in (gameData=0x' +
              (g >>> 0).toString(16) + ' p1=0x' + (p1 >>> 0).toString(16) + ' mainRoom=0x' +
              (mr >>> 0).toString(16) + ' tree=' + (mr ? tlU32(mr, 0x64) : '-') + ')');
        }
        return;
      }
      /* ⚠ THE WHOLE SEQUENCE, in the order dyn_collision2 proved. The first attempt called only
         AddDynamicGeom and the log said it all: "registered as a DYNAMIC geom (dynId now 0x0)" --
         it ran and did nothing, because without a dynamic container on the room its (NOPed)
         assert just falls through. The room's "has a container" byte is reset first, exactly as
         `test_level` and `world spawn` do it. CreateDynamicTrees is only for a room that has no
         trees yet: at level load it already has them, and AddDynamicGeom adds into the existing
         tree regardless -- which is why the tables ended up solid. */
      tlNopAssert();
      var mrp = ptr(mr);
      try { mrp.add(0x69).writeU8(0); } catch (e) { }
      new NativeFunction(ptr(TL_MAKE_DYN), 'void', ['pointer', 'int'], 'thiscall')(mrp, 1);
      if (tlU32(mr, 0x64) === 0) {
        new NativeFunction(ptr(TL_CREATE_DYN), 'void', ['pointer'], 'thiscall')(mrp);
      }
      if (tlU32(ptr(bg), 0x3c) === 0) ptr(bg).add(0x3c).writeU32(1);
      var addRet = new NativeFunction(ptr(TL_ADD_DYN), 'pointer', ['pointer', 'pointer'],
                                      'thiscall')(mrp, ptr(bg));
      mpDyn[k] = 1;
      log('multiplayer: body ' + k + ' into the dynamic quadtree: ret=' + addRet +
          ' dynId=0x' + (worldU32(ptr(bg), 0x64) >>> 0).toString(16) +
          ' roomHasContainer=' + mrp.add(0x69).readU8() +
          ' tree=0x' + (tlU32(mr, 0x64) >>> 0).toString(16));
    } catch (e) { mpDyn[k] = 'failed'; log('multiplayer: dynamic registration failed: ' + e); }
  }

  /* ---------- A BODY OF OUR OWN, BUILT BY THE ENGINE'S OWN FACTORY ----------------------------

     The author: "cant we make a fresh clone belonging too nothing like the vase?" and "no reason too not
     make the other player an unique copy no". Right on both counts, and the hard part is already
     done -- Tools/docs + the spawn notes have a live-validated recipe:

       1. keep a fresh "factory this" by watching natural calls to 0x4fcad0 (it fires constantly
          for thrown items and effects). It MUST be the latest one: the donor can be freed.
       2. 0x4fcad0(factoryThis, name, 0x2007fa = ZFFActor, 1) -> a real ZFFActor body,
          vtable 0x78adf4, verified identical to the enemy bodies the engine makes itself.
       3. 0x4fa8b0(factoryThis, body) registers it (non-zero = success).

     Step 4 of that recipe builds the ZSamurai AI wrapper, and that is the step that needed scene
     context and crashed -- which is exactly the step we do not want. No wrapper means no AI at
     all: nothing to disable, nothing to fight, no squad, no leash, no culler acting on a soldier
     script, and no samurai standing in the level before anyone joins.

     And unlike the hand-built second player (`p2`), this body's geom comes from the ENGINE's
     allocator, so it has a real index in the flat geom pool -- which is the exact reason that one
     could never be drawn. It is still a ZFFActor, so the animation slots (383 by name, 384 by
     index, 100 to play) work on it just as they do on a borrowed enemy.

     Only position and which animation to play need to cross the network, which is what she said.  */
  /* ⚠ OFF. The factory body builds and registers perfectly but its geom never gets a DRAW ENTRY,
     so it is never rendered -- and while it was on, the agent took one of these as the remote
     body and therefore never borrowed the level's enemy. The enemy then kept its AI and carried
     on attacking: "still has ai". Parked until the draw-entry assignment is found. */
  /* ⚠ OFF, AND STAYING OFF. Calling into the room's own registration crashed a copy. The vtable
     layout is right (139 slots, verified) but these calls plainly expect a geom the scene loader
     built, with state a factory body does not have -- and a wrong assumption there is a native
     crash, not something a try/catch can absorb. A from-scratch body is not worth crashing her
     game for while a working configuration exists. */
  var MP_OWN_BODY = false;
  var MP_TYPEID_ZFFACTOR = 0x2007fa;
  var mpFactoryThis = null, mpFactoryAt = 0;
  try {
    Interceptor.attach(ptr(dcva(0x4fcad0)), { onEnter: function () {
      mpFactoryThis = this.context.ecx;        // the latest, never the first
      mpFactoryAt = Date.now();
    }});
  } catch (e) { log('mp: cannot watch the entity factory: ' + e); }

  /* ---------- THE DRAW ENTRY: why an engine-built body is invisible -------------------------- */
  /* A geom with m_lDrawEntryId (+0x58) == 0 is in no draw list and is never drawn, and nothing we
     ever set made one appear. Read off retail (Tools/ghidra_project/draw_entry_decomp.txt):

       __thiscall FUN_0046ee30(this = renderer, geom, arg2)      // "make sure geom is drawable"
           if (geom->+0x58) return this->+0x34cd8[geom->+0x58];  // already has one
           entry = FUN_0046ede0(geom, 0, arg2);                  // ask the factories
           entry->+0xc |= 0x40;
           geom->+0x58 = FUN_0046e840(entry);                    // <-- assigned HERE
           this->+0x54cf0[this->+0x54cec++] = entry;             // into the active list

     and the factory call is a chain of responsibility over a global list at 0x8dad10:

       FUN_0046ede0(geom, 0, arg2):  for (n = *0x8dad10; n; n = n->next)
                                         if ((e = n->handler({arg2, geom, 0}))) return e;
                                     return 0;                   // nobody RECOGNISED the geom

     So a draw entry is not a flag we forgot to set -- it is granted by whichever registered factory
     recognises the geom. That is the real shape of the wall, and it is testable: capture `this` and
     a real `arg2` from the engine's own calls (they happen all through a level load), then ask the
     same question about our body and see whether any factory takes it.

     The convention is read from the bytes, not the decompiler, which listed three params while the
     call site passes two: `push ebx / mov ebx,[esp+8]` = the geom, `mov edi,ecx` = this,
     `mov eax,[esp+0x14]` = arg2. */
  var drawThis = null, drawArg2 = null, drawSeen = 0, drawGeomSeen = 0;
  try {
    Interceptor.attach(ptr(dcva(0x46ee30)), { onEnter: function (a) {
      drawThis = this.context.ecx;        // the renderer that owns the draw lists
      drawArg2 = a[1];                    // whatever the engine passes; replayed verbatim
      drawGeomSeen = a[0];
      drawSeen++;
    }});
  } catch (e) { log('mp: cannot watch the draw-entry assigner: ' + e); }
  globalThis.__mpDrawReady = function () { return !!drawThis; };
  var mpNewQueue = [], mpNewMade = [], mpNameStr = null, mpOwn = {};
  globalThis.__mpNewBody = function (pos, prim) {
    if (!MP_OWN_BODY) return false;
    if (mpNewQueue.length > 2) return false;
    mpNewQueue.push({ pos: [pos[0], pos[1], pos[2]], prim: prim | 0 });
    return true;
  };
  /* Bodies we have built and nobody has claimed yet. The agent takes from here. */
  globalThis.__mpTakeBody = function () { return mpNewMade.length ? mpNewMade.shift() : null; };
  globalThis.__mpFactoryReady = function () { return !!mpFactoryThis; };
  function mpNewTick() {
    if (!mpNewQueue.length) return;
    if (!mpFactoryThis) {
      if (Date.now() - (mpNewWhy || 0) > 5000) {
        mpNewWhy = Date.now();
        log('mp body: no factory context captured yet (throw something, or wait for an effect)');
      }
      return;
    }
    var job = mpNewQueue.shift();
    try {
      if (!mpNameStr) { mpNameStr = Memory.allocAnsiString('MPRemoteBody'); MP_KEEP.push(mpNameStr); }
      var alloc = new NativeFunction(ptr(dcva(0x4fcad0)), 'pointer',
                                     ['pointer', 'pointer', 'uint', 'uint'], 'thiscall');
      var body = alloc(mpFactoryThis, mpNameStr, MP_TYPEID_ZFFACTOR, 1);
      if (!body || body.isNull()) { log('mp body: the factory returned nothing'); return; }
      var vt = worldU32(body, 0) >>> 0;
      if (vt !== 0x78adf4) {
        log('mp body: built something that is not a ZFFActor (vtable 0x' + vt.toString(16) + ')');
        return;
      }
      var reg = new NativeFunction(ptr(dcva(0x4fa8b0)), 'uint32',
                                   ['pointer', 'pointer'], 'thiscall')(mpFactoryThis, body);
      var bg = worldU32(body, 4) >>> 0;
      if (bg && job.prim) {
        try { ptr(bg).add(0x68).writeU32(job.prim); } catch (e) { }   // its mesh, before first draw
      }
      log('mp body: BUILT ' + body + ' (vtable ok, register=' + reg + ', geom 0x' +
          bg.toString(16) + ', prim ' + job.prim + ')');
      /* FINISH IT, THEN PLACE IT THE VASE WAY.

         MoveToMatPos on a body this fresh dies on a null dereference ("could not place it: access
         violation accessing 0x0") -- the actor's movement machinery expects an entity the scene
         loader has finished setting up. Two things follow:

           * PostLoad (0x5c4cd0) is the "finish this entity" call the second-player recipe used
             after RegisterBody, so it gets its chance first;
           * the position is written straight onto the geom (+0x24), which is how the clone path
             moves things -- plain floats, nothing to dereference, and the very thing the author pointed
             at: the vase moved that way and never fought anyone.

         Every step is logged with the draw entry after it, so whichever one makes the body real
         is visible rather than inferred. */
      try {
        new NativeFunction(ptr(dcva(0x5c4cd0)), 'void', ['pointer'], 'thiscall')(body);
        log('mp body: PostLoad ok, draw=' + (bg ? ptr(bg).add(0x58).readU16() : '-'));
      } catch (e) { log('mp body: PostLoad failed: ' + e); }
      if (bg) {
        try {
          ptr(bg).add(0x24).writeFloat(job.pos[0]);
          ptr(bg).add(0x28).writeFloat(job.pos[1]);
          ptr(bg).add(0x2c).writeFloat(job.pos[2]);
          ptr(bg).add(0x30).writeFloat(job.pos[0]);        // centre too: that is what culling uses
          ptr(bg).add(0x34).writeFloat(job.pos[1]);
          ptr(bg).add(0x38).writeFloat(job.pos[2]);
          if ((worldU32(ptr(bg), 0x4c) >>> 0) === 0) ptr(bg).add(0x4c).writeFloat(120.0);
          log('mp body: placed by hand at ' + job.pos.map(function (v) {
                return Math.round(v); }).join(','));
        } catch (e) { log('mp body: geom write failed: ' + e); }
      }
      /* ⚠ PUT IT IN THE ROOM -- the call I had never made.

         The prototype documents the whole room API, and the retail table at 0x777e14 has exactly
         the 139 slots the prototype's ZROOM has, so these are callable by slot like the rest:

             93  ZROOM::AttachGeom(ZGEOM*)          put this geom IN this room
             94  ZROOM::DetachGeom
            130  ZROOM::AddDynamicGeomToRoom        the room-level dynamic add
            110/115/118  MakeDynamicContainer / AddDynamicGeom / CreateDynamicTrees
                         -- which are the raw 0x510da0 / 0x510f10 / 0x5125b0 I had been calling

         I was using the low-level TREE functions and never the room's own AttachGeom, which is
         what registers a geom with a room -- and a geom no room knows about is a geom with no
         draw entry, which is exactly where the factory body stalled (draw=0). */
      try {
        var g2 = tlU32(0x863810, 0), pr2 = g2 ? tlU32(g2, 0xa8) : 0;
        var mroom = pr2 ? tlU32(pr2, 0x98) : 0;
        var rvtAddr = mroom ? (worldU32(ptr(mroom), 0) >>> 0) : 0;
        if (mroom && rvtAddr !== 0x777e14) {
          /* ⚠ Only call these slots on the table whose layout was actually verified: retail
             0x777e14 has exactly the 139 slots the prototype's ZROOM has. On anything else the
             slot numbers mean something different, and a wrong slot is a native crash, not an
             exception we can catch. */
          log('mp body: the main room has vtable 0x' + rvtAddr.toString(16) +
              ', not the verified ZROOM 0x777e14 -- not calling room slots');
          mroom = 0;
        }
        if (mroom) {
          var rvt = ptr(rvtAddr);
          var before = bg ? ptr(bg).add(0x58).readU16() : -1;
          new NativeFunction(rvt.add(93 * 4).readPointer(), 'void',
                             ['pointer', 'pointer'], 'thiscall')(ptr(mroom), body);
          var after = bg ? ptr(bg).add(0x58).readU16() : -1;
          log('mp body: ZROOM::AttachGeom -> draw entry ' + before + ' -> ' + after);
          if (after === 0) {
            new NativeFunction(rvt.add(130 * 4).readPointer(), 'void',
                               ['pointer', 'pointer'], 'thiscall')(ptr(mroom), body);
            log('mp body: AddDynamicGeomToRoom -> draw entry ' +
                (bg ? ptr(bg).add(0x58).readU16() : -1));
          }
        } else {
          log('mp body: no main room to attach to');
        }
      } catch (e) { log('mp body: AttachGeom failed: ' + e); }
      try {
        var vtn = ptr(worldU32(body, 0));
        new NativeFunction(vtn.add(364 * 4).readPointer(), 'void',
                           ['pointer', 'int'], 'thiscall')(body, 1);     // SetVisible
        new NativeFunction(vtn.add(34 * 4).readPointer(), 'void',
                           ['pointer', 'int'], 'thiscall')(body, 1);     // Display
        new NativeFunction(vtn.add(20 * 4).readPointer(), 'void',
                           ['pointer', 'int'], 'thiscall')(body, 1);     // Activate
        log('mp body: visible+displayed+active, draw=' + (bg ? ptr(bg).add(0x58).readU16() : '-'));
      } catch (e) { log('mp body: visibility calls failed: ' + e); }
      if (bg) {
        log('mp body: after placing -- draw=' + ptr(bg).add(0x58).readU16() +
            ' roomNr=' + ptr(bg).add(0x5a).readU16() +
            ' control=0x' + (worldU32(ptr(bg), 0x3c) >>> 0).toString(16) +
            ' pos=' + [worldF32(body, 0x458), worldF32(body, 0x45c), worldF32(body, 0x460)]
              .map(function (v) { return Math.round(v); }).join(','));
      }
      /* ⚠ ONLY HAND IT OVER IF IT CAN ACTUALLY BE SEEN. A body with no draw entry is never
         rendered, and handing one to the session is what made the agent stop borrowing the level's
         enemy -- so the remote player was invisible AND the samurai kept its AI ("still has ai").
         If the draw entry is still 0 after everything above, this body is discarded and the
         borrow path runs instead, which is the configuration that works today. */
      var drawn = bg ? ptr(bg).add(0x58).readU16() : 0;
      if (!drawn) {
        log('mp body: discarded -- still no draw entry, falling back to borrowing a level enemy');
        return;
      }
      mpOwn[String(body)] = 1;             // ours: moved by writing the geom, never by slot 144
      mpNewMade.push(String(body));
    } catch (e) { log('mp body: build failed: ' + e); }
  }
  var mpNewWhy = 0;

  /* WHERE THE HITCH ACTUALLY IS.

     "still lags" -- and "is it because we are using frida?" deserves a measured answer rather
     than an opinion. Our own work is already measured at 0.00-0.01ms per body move, so this times
     the WHOLE frame and reports any frame over MP_SPIKE_MS together with how long our part of it
     took. If a 300ms frame contains 0.2ms of our code, the hitch is the engine (a level build),
     and no hook framework would change it. If our share is large, it is ours to fix. */
  /* ⚠ OFF. Both draw-entry "repairs" are disabled by this flag.
     They never worked -- the log says so: "SetVisible+Display -> entry 0" and "MakeActive put it
     back (entry now 0, 2 times so far)" -- so they fired every frame, calling MakeActive on a geom
     over and over. That is the double-registration risk flagged when it was written, and a copy
     died. An ineffective fix that can corrupt a room list is worse than the symptom it chases. */
  var MP_REPAIR_DRAW = false;
  var MP_SPIKE_MS = 120;
  var mpFrameAt = 0, mpSpikes = 0, mpOurMs = 0;
  function mpSpikeTick(ourMs) {
    var now = Date.now();
    if (mpFrameAt) {
      var gap = now - mpFrameAt;
      if (gap > MP_SPIKE_MS) {
        mpSpikes++;
        if (mpSpikes <= 12 || (mpSpikes % 25) === 0) {
          var n = 0;
          for (var _q in mpTargets) n++;
          log('multiplayer: FRAME TOOK ' + gap + 'ms -- our share ' + ourMs.toFixed(2) +
              'ms (bodies ' + n + ', spike #' + mpSpikes + ')');
        }
      }
    }
    mpFrameAt = now;
  }

  function mpSmoothTick() {
    var _t0 = Date.now();
    mpNewTick();
    if (mpTargetsAny()) mpNoPrompt();
    for (var k in mpTargets) {
      mpNoBlock();
      var t = mpTargets[k];
      var zgp;
      try { zgp = ptr(k); } catch (e) { delete mpTargets[k]; continue; }
      // the actor may have been freed (killed, the level unloaded) since it was last told
      var live = false;
      try { live = (worldU32(zgp, 0) >>> 0) === 0x78adf4; } catch (e) { live = false; }
      if (!live) { delete mpTargets[k]; continue; }
      var nowMs = Date.now();
      var dt = t.last ? (nowMs - t.last) : 16;
      t.last = nowMs;
      if (dt < 1) dt = 1; else if (dt > 250) dt = 250;   // a stall must not fling the body
      /* ⚠ DO NOT READ THE ACTOR'S POSITION BACK. +0x458 is the AI's cached position: with the
         script disabled nothing updates it, and the log proves it -- byte-identical for 25 seconds
         while both players were moving and fighting. Reading it made every delta nonsense, and
         when the stale value happened to match the target the move was SKIPPED altogether, so a
         hit could displace the body with nothing ever putting it back.

         So we remember where we put it instead (dead reckoning, which is what any remote-entity
         interpolator does) and place it from that. We know exactly where it was told to be. */
      /* ⚠ READ IT BACK AFTER ALL. I claimed this field was dead because it sat byte-identical for
         25 seconds -- but the players were standing still fighting at the time, and later in the
         same log it reads exactly the other copy's own position. It tracks. The build that read it
         is also the best this has looked ("position was showing"), so dead reckoning is dropped:
         reading the truth beats believing our own commands, and it self-corrects when the engine
         puts the body somewhere else. */
      var cx, cy, cz;
      if (mpOwn[k]) {
        /* ours: the geom's own position is the truth, since nothing else writes it */
        try {
          var cbg = worldU32(zgp, 4) >>> 0;
          if (!cbg) continue;
          cx = worldF32(ptr(cbg), 0x24); cy = worldF32(ptr(cbg), 0x28);
          cz = worldF32(ptr(cbg), 0x2c);
        } catch (e) { continue; }
      } else {
        try {
          cx = worldF32(zgp, 0x458); cy = worldF32(zgp, 0x45c); cz = worldF32(zgp, 0x460);
        } catch (e) { continue; }
      }
      /* IN THE WORLD AND OFF ITS LEASH, before anything else -- and every frame, because the
         script writes these back. Done even when the body is already where it belongs: being
         culled is what made it vanish while standing still. */
      mpMakeDynamic(k, zgp);                 // once: into the quadtree that follows it anywhere
      mpHold(k, t.tgt);
      /* Position correction and locomotion are separate: keep the proxy's Ninja animation matched
         to the remote player's measured speed even when the native move request is unavailable. */
      mpClipFor(k, zgp, t.speed || 0);
      /* ⚠ THE DRAW-LIST REPAIR BELONGS HERE, not inside the move. "model was showing untill i hit
         the other player": a hit can unlink the geom while the body is standing still, and a body
         that is already where it belongs never reaches the move code -- so the repair never ran
         for the one case that needed it. Checked every frame now, and still only acted on when the
         entry really is 0, so a linked geom is never added twice. */
      try {
        var bgf = worldU32(zgp, 4) >>> 0;
        if (bgf && ptr(bgf).add(0x58).readU16() === 0 && MP_REPAIR_DRAW) {
          /* ⚠ MakeActive does NOT restore a draw entry -- the log said so plainly: "had no draw
             entry -- MakeActive put it back (now 0)". The right pair is the visibility one:
                 34  ZGEOM::Display(bool)      37  ZGEOM::Invisible(bool)
                364  ZActor::SetVisible(bool) 363  ZActor::IsVisible()
             Something is making the body invisible (a hit, or the engine's own culling), and
             Display/SetVisible are the calls that undo exactly that. Still only on a zero entry,
             so nothing is ever registered twice. */
          var vtv = ptr(worldU32(zgp, 0));
          var wasVis = -1;
          try {
            wasVis = new NativeFunction(vtv.add(363 * 4).readPointer(), 'int',
                                        ['pointer'], 'thiscall')(zgp);
          } catch (e) { }
          try {
            new NativeFunction(vtv.add(364 * 4).readPointer(), 'void',
                               ['pointer', 'int'], 'thiscall')(zgp, 1);
          } catch (e) { }
          try {
            new NativeFunction(vtv.add(34 * 4).readPointer(), 'void',
                               ['pointer', 'int'], 'thiscall')(zgp, 1);
          } catch (e) { }
          mpRelink.n++;
          if (Date.now() - (mpRelink.said || 0) > 5000) {
            mpRelink.said = Date.now();
            var nowVis = -1;
            try {
              nowVis = new NativeFunction(vtv.add(363 * 4).readPointer(), 'int',
                                          ['pointer'], 'thiscall')(zgp);
            } catch (e) { }
            log('multiplayer: body ' + k + ' had no draw entry (IsVisible ' + wasVis + ') -- ' +
                'SetVisible+Display -> entry ' + ptr(bgf).add(0x58).readU16() +
                ', IsVisible ' + nowVis + ', ' + mpRelink.n + ' repairs');
          }
        }
      } catch (e) { }
      /* ITS HEALTH, AND WHAT A HIT ACTUALLY DOES TO IT -- every frame, not twice a second.

         "position was showing untill i hit the other player": the position fix held, and now the
         HIT is what makes it vanish. That lines up with the smoke cloud she wants gone -- hit,
         smoke, gone -- which is what a samurai does when it dies or smoke-bombs away. So the
         health is pinned hard (max raised first, then refilled), and every change in health or in
         IsDead is logged with where the body was at that moment, so the next round knows whether
         it died, teleported, or left the draw list.
             385 SetHitpoints   386 GetHitpoints   387 SetMaxHitpoints   220 IsDead          */
      try {
        var vth = ptr(worldU32(zgp, 0));
        if (!t.hpInit) {
          t.hpInit = 1;
          new NativeFunction(vth.add(387 * 4).readPointer(), 'void',
                             ['pointer', 'float'], 'thiscall')(zgp, 9999.0);
          t.hp0 = 9999.0;
        }
        var hp = new NativeFunction(vth.add(386 * 4).readPointer(), 'float',
                                    ['pointer'], 'thiscall')(zgp);
        var dead = new NativeFunction(vth.add(220 * 4).readPointer(), 'int',
                                      ['pointer'], 'thiscall')(zgp);
        if (t.hpWas === undefined) t.hpWas = hp;
        if (Math.abs(hp - t.hpWas) > 0.5 || dead !== (t.deadWas || 0)) {
          var bg2 = worldU32(zgp, 4) >>> 0;
          log('multiplayer: body ' + k + ' HP ' + t.hpWas.toFixed(0) + ' -> ' + hp.toFixed(0) +
              ', dead=' + dead + ', at ' + [cx, cy, cz].map(function (v) {
                return Math.round(v); }).join(',') +
              (bg2 ? (' draw=' + ptr(bg2).add(0x58).readU16() +
                      ' dynId=0x' + (worldU32(ptr(bg2), 0x64) >>> 0).toString(16)) : ''));
          t.hpWas = hp;
          t.deadWas = dead;
        }
        if (hp < t.hp0) {
          new NativeFunction(vth.add(385 * 4).readPointer(), 'void',
                             ['pointer', 'float'], 'thiscall')(zgp, t.hp0);
        }
      } catch (e) { }
      var dx = t.tgt[0] - cx, dy = t.tgt[1] - cy, dz = t.tgt[2] - cz;
      var d2 = dx * dx + dy * dy + dz * dz;
      /* AND RE-PLACE IT EVEN WHEN IT HAS NOT MOVED, twice a second. A body knocked aside by a hit
         has to be put back, and "it is already where we want it" is exactly when nothing else
         would do that. */
      if (d2 < MP_EPS * MP_EPS && nowMs - (t.refreshAt || 0) < 500) continue;
      if (d2 < MP_EPS * MP_EPS) t.refreshAt = nowMs;
      /* ⚠ The anti-fight backoff that used to be here is GONE. It paused the follow for 300ms at
         a time whenever the body looked "stuck", and it looked stuck constantly -- because the
         check read the position back in the SAME frame as the move, before the engine had updated
         it. So it was stuttering the follow on the strength of a measurement that could not work. */
      var mi = mpMissOf(k);
      /* ⚠ WALK IT, DO NOT PLACE IT.

         This is the lesson the player-teleport work already wrote down, one screen up in this very
         file: "Writing it every tick ... the player flew to the point, accelerated, teleported
         around and the game crashed. Repeated placement fights the character physics -- place him
         once and leave him alone." Beaming a body 60 times a second IS the jitter. The author put it
         better: the vase moved perfectly smoothly, because a vase has no character controller to
         turn each placement into velocity.

         So the engine is asked to WALK the body instead: ZActor::MoveToPosition(pos, dir), slot
         338, which is how the game moves its own characters -- and a character that walks plays
         its walk and run animations by itself, which with the level's ninja animation set is a
         running Hiro for free. An order is given when the destination has really moved, not every
         frame. Placement is kept for the one case walking cannot serve: a jump too big to walk
         (a respawn, a park, the first appearance). */
      /* ⚠ WALK ORDERS ARE OFF. Measured: 122 orders given, every one came back 1, and the body
         ignored all of them and carried on as a samurai -- its combat goal simply outranks a move
         order. With the AI removed entirely (which is the point of this test) there is no script
         left to walk it anyway, so the body is placed again. Nothing should be integrating that
         placement into velocity once the script is gone, which is the vase's situation.
         The code is kept because walking IS the right answer for a body that keeps its script. */
      var far2 = MP_SNAP * MP_SNAP;
      var jump = !!t.snapNow || d2 > far2;
      var sp2 = t.speed || 0;
      /* WHICH GAIT, measured from the player's own movement -- and -1 for "not moving", which is
         a STATE of its own rather than merely an absence of orders. That absence is the whole of
         "when other players stop moving their last animation frame gets stuck": nothing ever told
         the body it had arrived, so its move task kept the locomotion clip it was holding. */
      var gait = sp2 < MP_STOP ? -1
               : (sp2 < MP_WALK_MAX ? MS_WALK : (sp2 < MP_RUN_MAX ? MS_RUN : MS_SPRINT));
      /* A changed gait is worth acting on at once, but not more than ten times a second: a player
         hovering on a threshold would otherwise restart the move every frame. */
      var modeChanged = false;
      if (t.lastMode !== gait && nowMs - (t.modeAt || 0) > 100) {
        modeChanged = true;
        t.lastMode = gait;
        t.modeAt = nowMs;
      }
      var hh = (t.h === undefined) ? 0 : t.h;
      var dirx = Math.sin(hh), dirz = Math.cos(hh);
      /* Gait and facing are STATE, so they are kept in step even on a frame that issues no
         new order -- after a stop, no order meant the body kept whatever it was last doing. The
         writes themselves are in mpTaskTune, which picks the offsets from the task's own class. */
      if (MP_WALK) mpTaskTune(k, gait, dirx, dirz);
      if (MP_WALK && !jump) {
        /* STANDING STILL: say so once, after a short hold so the edge of the threshold does not
           flap, and then leave the body alone -- except that an idling body must not WANDER away
           (a tengu's idle goal is a wandering one), so a drift of more than MP_IDLE_DRIFT units
           puts it back on the walk path. */
        if (gait < 0 && d2 < MP_IDLE_DRIFT * MP_IDLE_DRIFT) {
          if (!t.stillSince) t.stillSince = nowMs;
          if (!t.idled && nowMs - t.stillSince > MP_STILL_MS) {
            t.idled = 1;
            t.told = null;                       // whatever it was walking to is finished
            /* ⚠ ORDER IT TO ARRIVE, once. Simply ceasing to order leaves the body mid-stride on
               an unfinished move with no idle -- "no animation standing still". One last order to
               the player's exact position lets the engine walk the final units and settle into
               its own idle, which is how a soldier ends a move on its own. */
            try {
              mpBeamPos.writeFloat(t.tgt[0]);
              mpBeamPos.add(4).writeFloat(t.tgt[1]);
              mpBeamPos.add(8).writeFloat(t.tgt[2]);
              mpBeamDir.writeFloat(Math.sin(t.h || 0));
              mpBeamDir.add(4).writeFloat(0.0);
              mpBeamDir.add(8).writeFloat(Math.cos(t.h || 0));
              new NativeFunction(ptr(worldU32(zgp, 0)).add(338 * 4).readPointer(), 'int',
                                 ['pointer', 'pointer', 'pointer'],
                                 'thiscall')(zgp, mpBeamPos, mpBeamDir);
            } catch (e) { }
            mpBodyIdle(k, zgp);
          }
          continue;
        }
        t.stillSince = 0;
        t.idled = 0;
        var moved2 = t.told ? ((t.tgt[0] - t.told[0]) * (t.tgt[0] - t.told[0]) +
                               (t.tgt[2] - t.told[2]) * (t.tgt[2] - t.told[2])) : 1e9;
        if ((moved2 > MP_ORDER * MP_ORDER || modeChanged) &&
            (modeChanged || nowMs - (t.toldAt || 0) > MP_ORDER_MS)) {
          t.told = [t.tgt[0], t.tgt[1], t.tgt[2]];
          t.toldAt = nowMs;
          try {
            /* FOLLOW THE REAL POSITION, AND FACE THE RIGHT WAY.

               The destination stays at the player's actual position (a speed-based lead made the
               body finish ahead after its player had stopped), and the direction argument is the
               player's own heading rather than the hardcoded (0,0,1) that made small turns
               invisible. */
            mpBeamDir.writeFloat(dirx);
            mpBeamDir.add(4).writeFloat(0.0);
            mpBeamDir.add(8).writeFloat(dirz);
            /* LEAD THE DESTINATION so the engine picks a gait to match. Direction comes from
               where the player actually moved (strafing included), not from their facing. */
            var leadX = t.tgt[0], leadZ = t.tgt[2];
            if (gait >= 0 && t.prevTgt) {
              var mvx = t.tgt[0] - t.prevTgt[0], mvz = t.tgt[2] - t.prevTgt[2];
              var mvl = Math.sqrt(mvx * mvx + mvz * mvz);
              if (mvl > 0.001) {
                var lead = Math.min(sp2 * MP_LEAD_S, MP_LEAD_MAX);
                leadX += (mvx / mvl) * lead;
                leadZ += (mvz / mvl) * lead;
              }
            }
            mpBeamPos.writeFloat(leadX);
            mpBeamPos.add(4).writeFloat(t.tgt[1]);
            mpBeamPos.add(8).writeFloat(leadZ);
            /* AND ORDER IT AT A GAIT.

               ZActor::MoveToPosition (slot 338) takes a point and a direction but NO moveset, so
               every order ran at the task's default -- "its using the slow walk animations for
               slow walk normal walk and sprint". The script itself has the call that does carry
               one, and the prototype gives its slot in every script class at once:

                   slot 34  CPPScript::ZSoldier::StartMovetoGoal(float (&)[3], MoveSet::EMoveSet)

               `bodygait off` goes back to the plain order, which is the path that was already
               smooth, so a bad outcome here costs a console command rather than a rebuild. */
            var gf = null, gsc = 0;
            if (MP_GAIT && gait >= 0) {
              gsc = mpBodyScript(k);
              if (gsc) gf = mpScriptSlot(gsc, MP_SC_MOVE, 'void',
                                         ['pointer', 'pointer', 'int']);
            }
            if (gf) {
              gf(ptr(gsc), mpBeamPos, gait);
              mpOrderStat.n++;
              mpOrderStat.last = 'goal ' + gait;
              mpGaitStat[gait === MS_WALK ? 'walk' : (gait === MS_RUN ? 'run' : 'sprint')]++;
              mpTaskTune(k, gait, dirx, dirz);    // the new task wants the same facing
            } else {
              var mv = ptr(worldU32(zgp, 0)).add(338 * 4).readPointer();
              var rc = new NativeFunction(mv, 'int', ['pointer', 'pointer', 'pointer'],
                                          'thiscall')(zgp, mpBeamPos, mpBeamDir);
              mpOrderStat.n++;
              if (rc) mpOrderStat.bad++;
              mpOrderStat.last = rc;
              /* Keep this path engine-driven. Falling through to MoveToMatPos when the path
                 result is nonzero caused visible jitter/teleporting on this live body. */
            }
          } catch (e) { mpOrderStat.err = '' + e; }
        }
        continue;                              // never beam a body that is on the walk-order path
      }
      var a = 1.0;                                 // a jump: put it there and let it walk from on
      t.snapNow = 0;
      t.told = null;                               // whatever it was walking to is void now
      /* AND NEVER MORE THAN MP_STEP IN ONE FRAME unless a jump was asked for. Smoothing closes a
         FRACTION of the gap, so a big gap moved a big distance in a single frame -- that is what
         "still teleporting" looks like from inside. MP_STEP is 60x running speed, so ordinary
         following never touches it; a long catch-up becomes a fast glide over a few frames
         instead of one jump. */
      var px = cx + dx * a, py = cy + dy * a, pz = cz + dz * a;
      if (!jump) {
        var sx = px - cx, sy = py - cy, sz = pz - cz;
        var step = Math.sqrt(sx * sx + sy * sy + sz * sz);
        if (step > MP_STEP) {
          var k2 = MP_STEP / step;
          px = cx + sx * k2; py = cy + sy * k2; pz = cz + sz * k2;
        }
      }
      /* A BODY WE BUILT IS WRITTEN, NOT COMMANDED. MoveToMatPos dies on a null dereference on a
         fresh factory body, and it is also the call that fights the character physics. Writing the
         geom's position and centre is what the vase does: nothing to dereference, nothing to
         fight, and the centre is what the renderer culls against. */
      if (mpOwn[k]) {
        try {
          var obg = worldU32(zgp, 4) >>> 0;
          if (obg) {
            var op = ptr(obg);
            op.add(0x24).writeFloat(px); op.add(0x28).writeFloat(py); op.add(0x2c).writeFloat(pz);
            op.add(0x30).writeFloat(px); op.add(0x34).writeFloat(py); op.add(0x38).writeFloat(pz);
          }
          t.cur = [px, py, pz];
        } catch (e) { }
        /* ⚠ Only when the engine is NOT walking the body. The name lookup comes back empty on
           this class ("clips stand/walk/run -> 0/0/0"), so this was starting clip 0 regardless --
           and it is redundant now: a walked body is animated by the engine, which is what made
           the movement smooth. */
        if (!MP_WALK) mpClipFor(k, zgp, t.speed || 0);
        continue;
      }
      try {
        mpBeamPos.writeFloat(px); mpBeamPos.add(4).writeFloat(py); mpBeamPos.add(8).writeFloat(pz);
        var f2 = ptr(worldU32(zgp, 0)).add(144 * 4).readPointer();
        var t0 = mpBeamStat.n < 600 ? Date.now() : 0;
        new NativeFunction(f2, 'void', ['pointer', 'pointer', 'pointer'], 'thiscall')(
          zgp, mpBeamDir, mpBeamPos);
        if (t0) { mpBeamStat.n++; mpBeamStat.us += (Date.now() - t0); }
        t.cur = [px, py, pz];                  // for the speed measurement only
        /* ⚠ RECOMPUTE WHAT THE RENDERER CULLS AGAINST.

           A geom is culled by its CENTRE and RADIUS (m_vCen +0x30, m_fRadius +0x4c), not by the
           actor's position field -- and if MoveToMatPos leaves those at the spot the level
           authored, then the moment the body moves away it is being tested against where it used
           to be, and disappears. That matches the symptom exactly: "the second i move a player it
           disapears", while a body standing still is fine.

           CalcCenSize (0x50cf10) is the engine's own "work out this geom's centre and size", the
           same function every prop passes through while a level is built, and it takes the
           wrapper (this = the actor) with the geom at +4. Calling it after a move is how the
           engine itself keeps those fields honest. */
        try {
          new NativeFunction(ptr(dcva(0x50cf10)), 'void', ['pointer'], 'thiscall')(zgp);
          mpCen.n++;
        } catch (e) { mpCen.err = '' + e; }
        /* ⚠ AND PUT IT BACK IN THE DRAW LIST IF THE MOVE TOOK IT OUT.

           "looks like the second i move a player it disapears for the othe player" -- that is the
           whole bug, stated exactly: the body is fine until we move it, so MoveToMatPos is
           unlinking the geom from the room/draw lists and nothing re-links it. Hitting it brought
           it back because combat makes the engine re-register it.

           m_lDrawEntryId (+0x58) reading 0 means "not in the draw list", so the repair is only
           done THEN -- ZGEOM::MakeActive (slot 22, no arguments) re-inserts it. Conditional on
           purpose: calling MakeActive on a geom that IS linked would add it twice, and a doubled
           room-list entry is far worse than an invisible body. */
        try {
          var bgp = worldU32(zgp, 4) >>> 0;
          if (bgp) {
            var de = ptr(bgp).add(0x58).readU16();
            if (de === 0 && MP_REPAIR_DRAW) {        /* off: see MP_REPAIR_DRAW */
              new NativeFunction(ptr(worldU32(zgp, 0)).add(22 * 4).readPointer(), 'void',
                                 ['pointer'], 'thiscall')(zgp);
              mpRelink.n++;
              mpRelink.after = ptr(bgp).add(0x58).readU16();
              if (mpRelink.n <= 3 || Date.now() - (mpRelink.said || 0) > 10000) {
                mpRelink.said = Date.now();
                log('multiplayer: body ' + k + ' was out of the draw list after a move -- ' +
                    'MakeActive put it back (entry now ' + mpRelink.after + ', ' + mpRelink.n +
                    ' times so far)');
              }
            }
          }
        } catch (e) { }
        /* WHAT ACTUALLY HAPPENED. Read the position straight back: if it is not where the call
           was told to put it, the engine resolved the move itself (collision, ground, pathfinder)
           and no amount of smoothing will close that gap. */
        /* ⚠ This compares against +0x458, which the log has now shown never updates while the
           script is disabled -- so it can only mislead. Kept wired but meaningless in the no-AI
           configuration; `bodyanim why` is only worth reading when a body keeps its script. */
        var err = 0, went = 0;
        if (mi.want) {
          var ex = cx - mi.want[0], ey = cy - mi.want[1], ez = cz - mi.want[2];
          err = Math.sqrt(ex * ex + ey * ey + ez * ez);
          went = Math.sqrt((cx - mi.wasAt[0]) * (cx - mi.wasAt[0]) +
                           (cy - mi.wasAt[1]) * (cy - mi.wasAt[1]) +
                           (cz - mi.wasAt[2]) * (cz - mi.wasAt[2]));
        }
        mi.want = [px, py, pz];
        mi.wasAt = [cx, cy, cz];
        mi.calls++;
        if (err > 10) {
          mi.refused++;
          if (err > mi.worst) mi.worst = err;
          if (went < 1) mi.stuck++; else mi.stuck = 0;
          if (mi.last.length >= 6) mi.last.shift();
          mi.last.push('wanted ' + mi.want[0].toFixed(0) + ',' + mi.want[2].toFixed(0) +
                       ' ended ' + cx.toFixed(0) + ',' + cz.toFixed(0) +
                       ' (off ' + err.toFixed(0) + ', it moved ' + went.toFixed(0) + ')');
        } else {
          mi.stuck = 0;
        }
      } catch (e) { }
    }
    /* IS THE BODY IN THE DRAW LIST AT ALL? "i can only see the other player after i hit him" is a
       visibility question, and a geom's own bookkeeping answers it: m_lDrawEntryId (+0x58) is the
       draw entry it was given, m_iRoomListNr (+0x5a) the room list it is chained into, and
       m_lControl (+0x3c) the flags that decide whether the room path even considers it. A body
       with no draw entry is not being culled by distance -- it was never in the list.
       Read-only, every 5 seconds, so the next step is chosen on evidence rather than on a call
       that could double-register an actor and take the game down. */
    if (Date.now() - mpGeomSaid > 5000) {
      mpGeomSaid = Date.now();
      for (var gk in mpTargets) {
        try {
          var gz = ptr(gk);
          var gbg = worldU32(gz, 4) >>> 0;
          if (!gbg) continue;
          var gp = ptr(gbg);
          /* THREE positions, because a skinned actor is matrix-driven: this project's own notes say
             Hiro's geom m_vPos (+0x24) reads [0,0,0] because the pose comes from bones, not from
             m_vPos. If the actor's own position (+0x458) moves while the geom's centre (+0x30)
             stays behind, then what we move and what the renderer culls against are two different
             things -- which would explain a body that vanishes the moment it moves. */
          log('multiplayer: body ' + gk + ' actorPos=' +
              [worldF32(gz, 0x458), worldF32(gz, 0x45c), worldF32(gz, 0x460)]
                .map(function (v) { return Math.round(v); }).join(',') +
              ' geomPos=' + [worldF32(gp, 0x24), worldF32(gp, 0x28), worldF32(gp, 0x2c)]
                .map(function (v) { return Math.round(v); }).join(',') +
              ' geomCen=' + [worldF32(gp, 0x30), worldF32(gp, 0x34), worldF32(gp, 0x38)]
                .map(function (v) { return Math.round(v); }).join(',') +
              ' radius=' + Math.round(worldF32(gp, 0x4c)));
          log('multiplayer: body ' + gk + ' geom 0x' + gbg.toString(16) +
              ' draw=' + gp.add(0x58).readU16() + ' roomNr=' + gp.add(0x5a).readU16() +
              ' prev=' + gp.add(0x5c).readU16() + ' next=' + gp.add(0x5e).readU16() +
              ' control=0x' + (worldU32(gp, 0x3c) >>> 0).toString(16) +
              ' dynId=0x' + (worldU32(gp, 0x64) >>> 0).toString(16) +
              ' prim=' + (worldU32(gp, 0x68) >>> 0));
        } catch (e) { }
      }
    }
    mpSpikeTick(Date.now() - _t0);

    /* DID THE ENGINE ACCEPT THE WALK ORDERS? MoveToPosition returns a path result, so a body
       that will not move says so rather than leaving us guessing -- a custom level's navmesh is
       generated (Tools/pf4.py), and a destination off it cannot be walked to. */
    if (mpOrderStat.n && Date.now() - (mpOrderStat.said || 0) > 10000) {
      mpOrderStat.said = Date.now();
      log('multiplayer: ' + mpOrderStat.n + ' walk orders, ' + mpOrderStat.bad +
          ' refused, last result ' + mpOrderStat.last +
          (mpOrderStat.err ? (', error ' + mpOrderStat.err) : ''));
    }
    /* AND WHETHER THE POSE SUBSTITUTION IS HAPPENING, into the log every 10s: how many bone
       palettes went by, how many were the player's, how many a body's, how many we replaced. */
    if (mpPoseOn && Date.now() - (mpPoseStat.said || 0) > 10000) {
      mpPoseStat.said = Date.now();
      if (mpPoseStat.seen) {
        log('multiplayer: bone palettes seen ' + mpPoseStat.seen + ', the player ' +
            mpPoseStat.mine + ', a body ' + mpPoseStat.theirs + ', replaced ' +
            mpPoseStat.wrote);
      }
    }
    // What the move costs, measured rather than assumed -- the old 4-per-second cap was a guess.
    if (mpBeamStat.n >= 600 && !mpBeamStat.said) {
      mpBeamStat.said = 1;
      log('multiplayer: ' + mpBeamStat.n + ' body moves took ' + mpBeamStat.us + 'ms in total (' +
          (mpBeamStat.us / mpBeamStat.n).toFixed(2) + 'ms each)');
    }
  }

  /* Ask ONE actor to go somewhere, through the engine's own polymorphic move (slot 144). Logged
     before and after so the result is objective. ⚠ frida's 'thiscall' counts the object as the
     first DECLARED argument, so a method taking (dir, pos) is declared with three pointers. */
  function beamActorNow(zg, pos) {
    var before = [worldF32(zg, 0x458), worldF32(zg, 0x45c), worldF32(zg, 0x460)];
    try {
      var pp = Memory.alloc(12), dd = Memory.alloc(12);
      pp.writeFloat(pos[0]); pp.add(4).writeFloat(pos[1]); pp.add(8).writeFloat(pos[2]);
      dd.writeFloat(0.0); dd.add(4).writeFloat(0.0); dd.add(8).writeFloat(1.0);
      var fn = ptr(worldU32(zg, 0)).add(144 * 4).readPointer();
      new NativeFunction(fn, 'void', ['pointer', 'pointer', 'pointer'], 'thiscall')(zg, dd, pp);
      log('beam: ' + zg + ' slot144=' + fn + '  from (' +
          before.map(function (v) { return v.toFixed(0); }).join(',') + ')  asked (' +
          pos.map(function (v) { return v.toFixed(0); }).join(',') + ')');
      /* ⚠ Sample over a few SECONDS, not once. The first attempt read the position in the same
         EndScene tick as the call and saw no change -- which cannot tell "the call does nothing"
         apart from "the engine applies it on its next AI or physics tick". */
      [250, 1000, 3000].forEach(function (ms) {
        setTimeout(function () {
          var now = [worldF32(zg, 0x458), worldF32(zg, 0x45c), worldF32(zg, 0x460)];
          var d = Math.max(Math.abs(now[0] - before[0]), Math.abs(now[1] - before[1]),
                           Math.abs(now[2] - before[2]));
          var near = Math.max(Math.abs(now[0] - pos[0]), Math.abs(now[1] - pos[1]),
                              Math.abs(now[2] - pos[2]));
          log('beam +' + ms + 'ms: at (' + now.map(function (v) { return v.toFixed(0); }).join(',') +
              ')  moved ' + d.toFixed(0) + ' from start, ' + near.toFixed(0) + ' from the target');
          if (ms === 3000) {
            pushLine('beam: moved ' + d.toFixed(0) + ' units after 3s (' +
                     near.toFixed(0) + ' from where it was asked to go)');
          }
        }, ms);
      });
    } catch (e) { log('beam: threw ' + e); pushLine('beam: ' + e); }
  }

  /* The nearest actor to the player, validated the way the world walk does it: a dword pointing
     into ninja.exe is only an object when bg = *(zg+4) and *(bg+0x60) == zg. */
  function nearestActor() {
    var me = worldPlayerPos();
    if (!me) return null;
    var mod = Process.findModuleByName('ninja.exe');
    var lo = mod.base.add(0x300000).toUInt32(), hi = mod.base.add(mod.size).toUInt32();
    var best = null, bestD = -1, scanned = 0;
    Process.enumerateRanges('rw-').forEach(function (r) {
      if (scanned > 0x18000000 || r.size > 0x4000000) return;
      scanned += r.size;
      var buf = null;
      try { buf = r.base.readByteArray(r.size & ~3); } catch (e) { return; }
      if (!buf) return;
      var u = new Uint32Array(buf);
      for (var k = 0; k < u.length; k++) {
        var v = u[k];
        if (v < lo || v >= hi) continue;
        var zg = r.base.add(k * 4);
        var bg = worldU32(zg, 0x4);
        if (!bg || worldU32(bg, 0x60) !== zg.toUInt32()) continue;
        if (v !== 0x78adf4) continue;                    // ZFFActor, RTTI-resolved
        var p = [worldF32(zg, 0x458), worldF32(zg, 0x45c), worldF32(zg, 0x460)];
        if (!isFinite(p[0]) || (p[0] === 0 && p[1] === 0 && p[2] === 0)) continue;
        var dx = p[0] - me[0], dy = p[1] - me[1], dz = p[2] - me[2];
        var d = dx * dx + dy * dy + dz * dz;
        if (d < 100) continue;                           // that is us
        if (bestD < 0 || d < bestD) { bestD = d; best = { zg: zg, pos: p }; }
      }
    });
    return best;
  }

  // ---- test_level: warp to C01, then spawn a solid stand-on-able platform (the PROVEN dynamic-geom
  // clone from Tools/dyn_collision2.py, shipped as the two-tables feature). We clone the Hiro's Table
  // ZGEOM at the player's feet and register it on the MAIN room's dynamic quadtree so it's solid.
  var TL_VT_STD = 0x7785e4, TL_VT_ROOM = 0x777e14;
  var TL_MAKE_DYN = 0x510da0, TL_CREATE_DYN = 0x5125b0, TL_ADD_DYN = 0x510f10;
  var TL_TABLE_POS = [-10425.599609375, 1073.6700439453125, 22118.400390625];   // Hiro's Table world pos in C01
  // Our own custom prop: chunks 12047-12053 appended to C01's .prm by Tools/build_custom_prop.py,
  // with its OWN collision record inserted into the .oct by Tools/build_prop_collision.py.
  // Nothing is borrowed from another prop -- prim 12053 has its own mesh, description and
  // octree record, so `spawn test` is a genuinely donor-free prop.
  // The props are baked into each LEVEL's .prm/.oct, so their PrimIds differ per level. Resolve at
  // spawn time by asking the engine which of the known ids actually exists here:
  //     PrimTable[id] = *(0x8b2798 + id*4)   (0 = not present in the loaded level)
  // Add a level's ids to these lists after running Tools/build_props_into_level.py on it.
  // Each entry is [primId, sizeX, sizeY, sizeZ] -- "does this id resolve" is NOT enough on its own:
  // C02 has more chunks than C01, so C01's ids resolve there too and would clone the wrong prop.
  // Verify the loaded prim header's BBOX matches the prop we built before accepting the id.
  var TL_TEST_PRIMS = [[12053, 50, 96, 50], [14186, 50, 96, 50]];        // C01, C02
  var TL_TERRAIN_PRIMS = [[12064, 500, 220, 500], [14193, 500, 220, 500]];
  var TL_TERRAIN2_PRIMS = [[14200, 5000, 640, 5000]];   // C02 only for now

  function tlPickPrim(list) {
    for (var i = 0; i < list.length; i++) {
      var id = list[i][0];
      try {
        var ph = tlU32(0x8b2798 + id * 4, 0);
        if (!ph) continue;
        if (tlU32(ph, 0) !== 0x00070100) continue;
        var bb = [];
        for (var k = 0; k < 6; k++) bb.push(tlF32(ph, 0x20 + k * 4));
        var dx = bb[3] - bb[0], dy = bb[4] - bb[1], dz = bb[5] - bb[2];
        if (Math.abs(dx - list[i][1]) < 2 && Math.abs(dy - list[i][2]) < 2 &&
            Math.abs(dz - list[i][3]) < 2) return id;
      } catch (e) { }
    }
    return 0;
  }
  var TL_TEST_PRIM = 12053;
  // `spawn test_terrain`: a 500x20x500 platform with a 500x200x20 wall along its -Z edge,
  // built by Tools/build_test_terrain.py through the same donor-free pipeline (own mesh, own
  // prim header, own .oct record, own outward-wound collision mesh, own texture material).

  var tlPollTimer = null, tlPollLeft = 0;    // background poll: wait for C01 to load, then spawn once
  function tlU32(a, o) { try { return ptr(a).add(o).readU32() >>> 0; } catch (e) { return 0; } }
  function tlF32(a, o) { try { return ptr(a).add(o).readFloat(); } catch (e) { return 0; } }
  function tlFindTable() {                                     // scan rw- memory for the table's world-pos bytes
    var pat = ''; for (var b = 0; b < 3; b++) { var by = new Uint8Array(new Float32Array([TL_TABLE_POS[b]]).buffer);
      for (var k = 0; k < 4; k++) pat += (pat ? ' ' : '') + ('0' + by[k].toString(16)).slice(-2); }
    var ranges = Process.enumerateRanges('rw-'), scanned = 0;
    for (var i = 0; i < ranges.length; i++) { var r = ranges[i]; if (r.size > 0x4000000) continue;
      scanned += r.size; if (scanned > 0x18000000) break;
      var ms; try { ms = Memory.scanSync(r.base, r.size, pat); } catch (e) { continue; }
      for (var j = 0; j < ms.length; j++) { var bg = ms[j].address.sub(0x24); var zg = ptr(tlU32(bg, 0x60));
        if (!zg.isNull() && tlU32(zg, 0x4) === bg.toUInt32() && tlU32(zg, 0) === TL_VT_STD) return bg; } }
    return null;
  }
  function tlFindDonor() {
    // ⚠ The scan below costs SECONDS on frida's thread, which starves the position reporting and
    // can stop a copy responding. The load-time catch above gives the same thing for nothing, so
    // it is used whenever the level has gone past us.
    if (freeDonorBg) return freeDonorBg;
    // ⚠ The scan below costs SECONDS on frida's thread, which starves the position reporting and
    // can stop a copy responding. The load-time catch above gives the same thing for nothing, so
    // it is used whenever the level has gone past us.
    if (freeDonorBg) return freeDonorBg;
    // Level-agnostic replacement for tlFindTable: that one scanned for a HARDCODED C01 world position,
    // so `spawn` only ever worked in C01. Any static prop that is attached to a room will do as the
    // clone source -- DuplicateInit copies its runtime shape and we overwrite the PrimId and bounds
    // straight afterwards. Prefer the one nearest the player so the clone lands in a loaded room.
    var me = worldPlayerPos();
    var best = null, bestD = -1, bestAny = null;
    // DuplicateInit attaches the clone to the DONOR's room, while AddDynamicGeom registers it on the
    // MAIN room. In C01 the hardcoded donor happened to live in the main room so those agreed; a
    // nearest-prop donor in another level often does not, and the clone then never shows up.
    // Prefer a donor whose room IS the main room.
    var pat = worldPat();
    var ranges = Process.enumerateRanges('rw-'), scanned = 0;
    for (var i = 0; i < ranges.length; i++) {
      var r = ranges[i]; if (r.size > 0x4000000) continue;
      scanned += r.size; if (scanned > 0x18000000) break;
      var ms; try { ms = Memory.scanSync(r.base, r.size, pat); } catch (e) { continue; }
      for (var j = 0; j < ms.length; j++) {
        var zg = ms[j].address, bg = ptr(tlU32(zg, 0x4) || 0);
        if (bg.isNull() || tlU32(bg, 0x60) !== zg.toUInt32()) continue;
        // bg+0x50 is m_pParent (another BASE GEOM), and the ROOM hangs off that parent's
        // m_pExtraGeom at +0x60 -- exactly what worldSpawnTable does. Testing bg+0x50's vtable
        // directly never matches, which is why no donor was found outside C01.
        var par = ptr(tlU32(bg, 0x50) || 0);
        if (par.isNull()) continue;
        var room = ptr(tlU32(par, 0x60) || 0);
        if (room.isNull() || tlU32(room, 0) !== TL_VT_ROOM) continue;
        if (!tlU32(bg, 0x68)) continue;                        // needs a real PrimId
        // The donor must be a RENDERED prop. Invisible helpers (trigger cylinders, ColiObj_ shells)
        // are ZSTDOBJs with a PrimId too, and cloning one gives the clone its non-rendering control
        // flags -- the spawn then reports success and nothing appears. m_lDrawEntryId (+0x58, low
        // u16) is 0 on those helpers and non-zero on props that are actually in a draw list.
        if (!(tlU32(bg, 0x58) & 0xffff)) continue;
        // Requiring the donor to be in the MAIN room was wrong: in C02 the main room holds only
        // helper objects, so that filter rejected every rendered prop and the fallback donor (in an
        // unrelated room) made DuplicateInit dereference null. Nearest rendered prop is both simpler
        // and safer -- it is in the room the player is actually standing in.
        if (!bestAny) bestAny = bg;
        if (!me) return bg;                                    // no player position: first valid one
        var dx = tlF32(bg, 0x24) - me[0], dy = tlF32(bg, 0x28) - me[1], dz = tlF32(bg, 0x2c) - me[2];
        var d = dx * dx + dy * dy + dz * dz;
        if (!isFinite(d)) continue;
        if (bestD < 0 || d < bestD) { bestD = d; best = bg; }
      }
    }
    return best || bestAny;
  }
  function tlPlayerFeet() {                                    // read-only best-effort player world pos
    try { var gd = ptr(0x86382c).readPointer(); if (gd.isNull()) return null;
      var pl = gd.add(0xa2c).readPointer(); if (pl.isNull()) return null;
      var pbg = ptr(tlU32(pl, 0x4)); if (pbg.isNull()) return null;
      var p = [tlF32(pbg, 0x24), tlF32(pbg, 0x28), tlF32(pbg, 0x2c)];
      // sanity: finite and within a few thousand units of the known table area (same C01 world frame)
      for (var k = 0; k < 3; k++) { if (!isFinite(p[k]) || Math.abs(p[k] - TL_TABLE_POS[k]) > 8000) return null; }
      return p;
    } catch (e) { return null; }
  }
  // The clone + collision path trips several non-fatal debug INT3 asserts (each is `cmp / jcc skip /
  // int3` — NOP the int3 and it falls through to the normal path, same as passing the check). Found by
  // disassembling the collision funcs: 0x47da98 (clone group-assert), CreateDynamicTrees@0x5125b0 checks
  // room+0x69 (has dyn container) & room+0x64 (tree not yet built), AddDynamicGeom@0x510f10 checks
  // room+0x69 & geom+0x3c. Surgical NOPs (no per-frame exception handler -> no freeze).
  var TL_ASSERTS = [0x47da98, 0x5125de, 0x5125e5, 0x510f1e, 0x510f29];
  var tlAssertNopped = false;
  function tlNopAssert() {
    if (tlAssertNopped) return;
    var done = [];
    for (var i = 0; i < TL_ASSERTS.length; i++) {
      try { var a = dcva(TL_ASSERTS[i]);
        if (a.readU8() === 0xCC) { Memory.protect(a, 1, 'rwx'); a.writeU8(0x90); done.push('0x' + TL_ASSERTS[i].toString(16)); }
      } catch (e) { log('test_level: NOP err @0x' + TL_ASSERTS[i].toString(16) + ' ' + e); }
    }
    tlAssertNopped = true;
    log('test_level: NOPed asserts ' + done.join(', '));
  }
  function spawnTestBox() {
    tlNopAssert();
    var tbg = tlFindTable();
    if (!tbg) { log('test_level: table not found (is C01 loaded?)'); return; }
    var tzg = ptr(tlU32(tbg, 0x60));
    var pbg = ptr(tlU32(tbg, 0x50)); var room = ptr(tlU32(pbg, 0x60));
    if (room.isNull() || tlU32(room, 0) !== TL_VT_ROOM) { log('test_level: no room'); return; }
    var g = tlU32(0x863810, 0), p1 = tlU32(g, 0xa8), mainRoom = tlU32(p1, 0x98);
    var feet = tlPlayerFeet();
    var cp = feet ? [feet[0], feet[1], feet[2]]
                  : [TL_TABLE_POS[0] + 205.0, TL_TABLE_POS[1], TL_TABLE_POS[2] - 193.0];
    log('test_level: table=' + tbg + ' room=' + room + ' mainRoom=0x' + mainRoom.toString(16) +
        ' SAME=' + (room.toUInt32() === mainRoom) + ' pos=' + (feet ? 'feet' : 'fixed'));
    var pos = Memory.alloc(12); pos.writeByteArray(Array.prototype.slice.call(new Uint8Array(new Float32Array(cp).buffer)));
    var name = Memory.allocUtf8String('testbox');
    try {
      var Dup = new NativeFunction(ptr(tlU32(ptr(tlU32(tzg, 0)), 79 * 4)), 'pointer',
        ['pointer', 'pointer', 'pointer', 'pointer', 'pointer', 'int'], 'thiscall');
      log('test_level: [1/5] calling Dup...');
      var ret = Dup(tzg, room, tbg, pos, name, 1);
      if (!ret || ret.isNull()) { log('test_level: clone failed (ret null)'); return; }
      var cbg = ptr(tlU32(ret, 0x4));
      var mr = ptr(mainRoom);
      log('test_level: [2/5] clone ok cbg=' + cbg + '; MakeDynamicContainer...');
      mr.add(0x69).writeU8(0);
      new NativeFunction(ptr(TL_MAKE_DYN), 'void', ['pointer', 'int'], 'thiscall')(mr, 1);
      log('test_level: [3/5] CreateDynamicTrees...');
      new NativeFunction(ptr(TL_CREATE_DYN), 'void', ['pointer'], 'thiscall')(mr);
      if (tlU32(cbg, 0x3c) === 0) ptr(cbg).add(0x3c).writeU32(1);
      log('test_level: [4/5] AddDynamicGeom...');
      var r = new NativeFunction(ptr(TL_ADD_DYN), 'pointer', ['pointer', 'pointer'], 'thiscall')(mr, cbg);
      log('test_level: [5/5] solid platform spawned (AddDynamicGeom ret=' + r + ')' + (feet ? ' under Hiro' : ' near start — walk onto it'));
    } catch (e) { log('test_level spawn err ' + e); }
  }
  /* ---------- `ghost`: draw a SECOND, fully animated Hiro, offset ----------
     The cheapest possible remote-player body, and the one that needs nothing from the entity
     system: when the game draws Hiro, draw him AGAIN with the bone palette shifted. Everything is
     already bound for that draw -- mesh, textures, shader, skinning -- so the duplicate is Hiro,
     animating exactly as the real one does, standing somewhere else.

     What makes it possible (measured by Tools/spawn_anim_record.py):
       * Hiro's body draws are EXACTLY (nv=700, pc=782) and (nv=834, pc=981);
       * the skinning matrices are vertex-shader constants from register 0, 3 regs per bone,
         row-major world x invBind -- so each bone's world translation is the `w` of its 3 regs,
         and adding an offset there moves the whole body.
     DrawIndexedPrimitive is vtable index 82, GetVertexShaderConstantF 95, Set 94.
     It is a VISUAL only: nothing collides with it and the AI cannot see it, which is what the
     shipped co-op mods do for remote players. */
  var ghostOn = 0, ghostHooked = 0, ghostBusy = 0, ghostDrew = 0, ghostFail = '';
  /* THE REMOTE PLAYERS, AS GHOSTS. Each entry is an offset from OUR player to theirs, so the
     duplicate Hiro the draw hook makes lands where they are. The session sets this every tick;
     `__mpGhostOn` switches the hook on the moment there is someone to draw.

     Why this and not an entity: the ghost needs nothing from the entity system -- no actor, no
     script, no squad, no room membership, no draw entry, nothing to cull and nothing with an AI.
     Those are precisely the things that have been making the body vanish, attack, block, poof and
     stand around in the level. The comment on the hook below is blunt about it: this is what the
     shipped co-op mods do for remote players. */
  globalThis.__mpGhostList = [];
  globalThis.__mpGhostSet = function (list) {
    globalThis.__mpGhostList = list || [];
    if (globalThis.__mpGhostList.length && !ghostOn) {
      ghostOn = 1;
      if (!ghostHooked) { try { ghostInstall(); } catch (e) { } }
      log('multiplayer: drawing ' + globalThis.__mpGhostList.length +
          ' remote player(s) as ghosts -- no entity, no AI, nothing to cull');
    }
    return ghostOn;
  };
  var ghostOff = [200.0, 0.0, 0.0], ghostRegs = 150;
  var ghostDIP = null, ghostGet = null, ghostSet = null, ghostA = null, ghostB = null;
  /* Hiro is not ONE draw: the body, the head, the sword, the sheath and the tie are separate draws
     ("its only hiros clothing missing face and sword" with the body signatures alone). They share
     one skinning palette, so the question "does this draw belong to Hiro" is answered by "was
     Hiro's palette the last one uploaded" -- which is cheap if the uploads are counted, and far
     cheaper than reading constants back on every draw. */
  var ghostGen = 0, ghostHiroGen = -1, ghostLearn = 0, ghostSigs = {};
  var ghostSet2 = {};        // the signatures `ghost learn` decided are the player
  var ghostDump = {}, ghostDumpOn = 0, ghostSkipped = {}, ghostRows = {};
  var ghostWorld = {}, ghostMe = null, ghostMeAt = 0;
  var charHooked = 0, charHits = [];
  var bpOn = 0, bpBefore = {}, bpAfter = null;
  function ghostInstall() {
    if (ghostHooked) return true;
    if (!S.dev) { ghostFail = 'no device yet'; return false; }
    try {
      var vt = S.dev.readPointer();
      ghostDIP = new NativeFunction(vt.add(82 * PS).readPointer(), 'int',
        ['pointer', 'uint', 'int', 'uint', 'uint', 'uint', 'uint'], 'stdcall');
      ghostGet = new NativeFunction(vt.add(95 * PS).readPointer(), 'int',
        ['pointer', 'uint', 'pointer', 'uint'], 'stdcall');
      ghostSet = new NativeFunction(vt.add(94 * PS).readPointer(), 'int',
        ['pointer', 'uint', 'pointer', 'uint'], 'stdcall');
      ghostA = Memory.alloc(ghostRegs * 16);        // the palette as bound
      ghostB = Memory.alloc(ghostRegs * 16);        // our shifted copy
      p2Keep.push(ghostA, ghostB);
      // every big upload to register 0 is a new skinning palette
      Interceptor.attach(vt.add(94 * PS).readPointer(), { onEnter: function (c) {
        try {
          if (c[1].toInt32() === 0 && c[3].toInt32() >= 60) ghostGen++;
        } catch (e) { }
      }});
      Interceptor.attach(vt.add(82 * PS).readPointer(), { onEnter: function (a) {
        if (bpOn) {
          var bk = a[4].toInt32() + ',' + a[6].toInt32();
          bpBefore[bk] = (bpBefore[bk] || 0) + 1;
        }
        if (!ghostOn || ghostBusy) return;
        if (Date.now() - ghostMeAt > 100) {     // per draw would be silly; per 100ms is plenty
          ghostMeAt = Date.now();
          try { ghostMe = worldPlayerPos(); } catch (e) { ghostMe = null; }
        }
        var nv = a[4].toInt32(), pc = a[6].toInt32();
        var isBody = (nv === 700 && pc === 782) || (nv === 834 && pc === 981);
        if (isBody) ghostHiroGen = ghostGen;     // that palette is the player's, from now on
        /* LEARN MODE RECORDS EVERYTHING, deliberately. Keying it on the known body signatures
           found nothing in one run -- the player draws through different LODs, so the signature to
           duplicate cannot be assumed. Record every indexed draw with the palette generation it
           ran under, and the player's parts show up as a group sharing one generation. */
        if (ghostDumpOn) {
          var dk = nv + ',' + pc;
          if ((isBody || ghostSet2[dk]) && !ghostDump[dk]) {
            try {
              /* WHERE does each part keep its transform, and where is VP?
                 A 4x4 affine's last row is (tx, ty, tz, 1), so a register whose w is exactly 1.0 is
                 the translation row of SOME matrix -- and its xyz says which: a world position runs
                 to thousands, a camera's VP translation looks different again. Scanning the first
                 48 registers for those rows locates each part's matrix block AND the VP needed to
                 move a WVP part in world space (WVP' = WVP . VP-1 . T . VP). */
              if (ghostGet(S.dev, 0, ghostA, 48) === 0) {
                var ones = [];
                for (var rr = 0; rr < 48; rr++) {
                  var w = ghostA.add(rr * 16 + 12).readFloat();
                  if (Math.abs(w - 1.0) < 0.0005) {
                    ones.push('c' + rr + '=(' +
                      ghostA.add(rr * 16).readFloat().toFixed(0) + ',' +
                      ghostA.add(rr * 16 + 4).readFloat().toFixed(0) + ',' +
                      ghostA.add(rr * 16 + 8).readFloat().toFixed(0) + ')');
                  }
                }
                ghostRows[dk] = ones.slice(0, 6).join(' ') || '(no w==1 row in c0..c47)';
              }
              if (ghostGet(S.dev, 0, ghostA, 8) === 0) {
                var f = [];
                for (var i = 0; i < 32; i++) f.push(ghostA.add(i * 4).readFloat());
                function nrm(a, b, c) { return Math.sqrt(a * a + b * b + c * c).toFixed(2); }
                ghostDump[dk] = {
                  rows: [nrm(f[0], f[1], f[2]), nrm(f[4], f[5], f[6]), nrm(f[8], f[9], f[10])],
                  cols: [nrm(f[0], f[4], f[8]), nrm(f[1], f[5], f[9]), nrm(f[2], f[6], f[10])],
                  r0: [f[0].toFixed(2), f[1].toFixed(2), f[2].toFixed(2), f[3].toFixed(1)],
                  r3: [f[12].toFixed(2), f[13].toFixed(2), f[14].toFixed(2), f[15].toFixed(1)]
                };
              }
            } catch (e) { }
          }
          return;
        }
        if (ghostLearn) {
          var key = nv + ',' + pc;
          var rec = ghostSigs[key] || (ghostSigs[key] = { n: 0, gens: {} });
          rec.n++;
          rec.gens[ghostGen % 1000] = 1;
          return;                                // learning only; nothing is drawn twice
        }
        /* WHICH DRAWS ARE THE PLAYER. Palette generation cannot answer it: each part uploads its
           own palette, 75 generations in 3 seconds for every signature. What does separate them is
           the DRAW COUNT -- the player's parts are drawn exactly as often as the body (x1293 each,
           measured, while other characters sat at x2155). So `ghost learn` takes the body's count
           and claims every signature that matches it, and that set is what gets duplicated. */
        if (!isBody && !ghostSet2[nv + ',' + pc]) return;
        ghostBusy = 1;
        try {
          if (ghostGet(S.dev, 0, ghostA, ghostRegs) === 0) {
            /* TWO LAYOUTS, and only one of them can be offset this way.
               A skinning palette is 3 regs per bone with the translation in each row's `w`
               (measured: reg3 = 1.00 0.03 0.02 -1.8 for the body). A part whose reg3.w is exactly
               1.0 is instead a full 4x4 with the translation in its LAST ROW (measured:
               -3.28 5.20 4977.12 1.0 -- that 4977 is a world coordinate), and those parts carry a
               WVP matrix, so translating them in world space needs VP-inverse (see
               hiro_sword_attach.json). Adding the offset to the row `w`s of one of those is what
               put the tie out to the right, so such a part is SKIPPED until it is done properly --
               a missing part is better than a part in the wrong place. */
            Memory.copy(ghostB, ghostA, ghostRegs * 16);
            /* TWO KINDS OF PART, told apart by what is in the constants rather than by guessing.
               * A skinned part is a bone palette: 3 regs per bone, the translation in each row's
                 `w`, and NO register in c0..c47 whose w is exactly 1. Offset the row `w`s.
               * An attached part (sword, holster) carries a WORLD matrix, whose last row is
                 (tx, ty, tz, 1). Measured on the sword: c12 = (-11430, 2499, 189) -- the player's
                 own world position. So the row to move is the w==1 row sitting near the player,
                 and because it is a WORLD matrix (not WVP) it needs no VP-inverse: add the offset
                 to that row and the part travels with the ghost.
               Offsetting the row `w`s of such a part is what sent the tie out to the side. */
            /* ONE COPY PER REMOTE PLAYER. The offset list is what the session fills in
               (__mpGhostList), each entry being that player's position minus ours -- so the
               duplicate lands exactly where they are. With no session it falls back to the single
               manual `ghost` offset, which is how it was used for the original experiment. */
            var offs = (globalThis.__mpGhostList && globalThis.__mpGhostList.length)
                     ? globalThis.__mpGhostList : [ghostOff];
            for (var gi = 0; gi < offs.length; gi++) {
            var ghostOff = offs[gi];
            var moved = 0;
            var me = ghostMe;
            if (me) {
              for (var rr = 0; rr < 48; rr++) {
                if (Math.abs(ghostA.add(rr * 16 + 12).readFloat() - 1.0) > 0.0005) continue;
                var wx = ghostA.add(rr * 16).readFloat();
                var wy = ghostA.add(rr * 16 + 4).readFloat();
                var wz = ghostA.add(rr * 16 + 8).readFloat();
                if (Math.abs(wx - me[0]) > 2500 || Math.abs(wy - me[1]) > 2500 ||
                    Math.abs(wz - me[2]) > 2500) continue;
                ghostB.add(rr * 16).writeFloat(wx + ghostOff[0]);
                ghostB.add(rr * 16 + 4).writeFloat(wy + ghostOff[1]);
                ghostB.add(rr * 16 + 8).writeFloat(wz + ghostOff[2]);
                moved++;
              }
            }
            if (!moved) {
              // a bone palette: 3 regs per bone, row-major, translation in the w of each row
              for (var r = 0; r + 2 < ghostRegs; r += 3) {
                for (var k = 0; k < 3; k++) {
                  var o = (r + k) * 16 + 12;
                  ghostB.add(o).writeFloat(ghostA.add(o).readFloat() + ghostOff[k]);
                }
              }
            } else {
              ghostWorld[nv + ',' + pc] = moved;
            }
            ghostSet(S.dev, 0, ghostB, ghostRegs);
            ghostDIP(S.dev, a[1].toUInt32(), a[2].toInt32(), a[3].toUInt32(),
                     a[4].toUInt32(), a[5].toUInt32(), a[6].toUInt32());
            }                                        // next remote player
            ghostSet(S.dev, 0, ghostA, ghostRegs);   // put it back for the real draw
            ghostDrew++;
          }
        } catch (e) { ghostFail = '' + e; ghostOn = 0; }
        ghostBusy = 0;
      }});
      ghostHooked = 1;
      return true;
    } catch (e) { ghostFail = '' + e; return false; }
  }

  /* ---------- the global TUNING block, captured at startup ----------
     Every gameplay tuning float lives in one struct; the registration routine (entry ~0x6f23e0)
     fills it key by key with this shape, read straight out of the exe:

       0x6f2cab  mov [ebp-0xeb8], "closecombat.fAttackInterval"
       0x6f2cb7  fld  [0x76bc6c]            <- the default, 5.0
       0x6f2cbd  lea  ecx,[esi+0x108]       <- the field

     `esi` is the struct, and it is only in a register inside that routine, so it is read at exactly
     that instruction and kept. That makes `closecombat.fAttackInterval` writable at runtime, which
     is what a co-op body needs: the remote player's body is a samurai and it swings at you. */
  var tuneBase = 0, tuneSaved = {};
  /* FIND the tuning struct by its contents. Tools/tuning_map.py reads the registration routine and
     gives every key's offset and default; three distinctive ones together identify the struct:
     +0xe8 = 120.0 (fInnerOrbitRadius), +0x108 = 5.0 (fAttackInterval), +0x11c = 7500.0
     (fCaptainRespawnThreshold). Reading `esi` at the registration `lea` gave a base whose +0x11c
     was 0.0 -- that register is not the struct, and the fingerprint does not care. */
  var tuneAll = [];
  function tuneFind(force) {
    if (tuneAll.length && !force) return tuneBase;
    /* EVERY instance, and never anchored on the field we change. There is more than one copy of
       this struct: the first match had +0x108 = 5.0 at scan time, and by the time `peace on` wrote
       it the value read 0.00 -- a template, while the AI reads another instance. So the anchors are
       three defaults we never touch (+0xe8 = 120 fInnerOrbitRadius, +0x110 = 450 fAttackVariation,
       +0x11c = 7500 fCaptainRespawnThreshold) and the write goes to all of them. */
    tuneAll = [];
    var scanned = 0;
    Process.enumerateRanges('rw-').forEach(function (r) {
      if (tuneAll.length >= 8 || scanned > 0x18000000 || r.size > 0x4000000) return;
      scanned += r.size;
      var buf = null;
      try { buf = r.base.readByteArray(r.size & ~3); } catch (e) { return; }
      if (!buf) return;
      var f = new Float32Array(buf);
      for (var i = 0; i + 0x48 < f.length && tuneAll.length < 8; i++) {
        if (f[i] !== 120.0) continue;
        if (f[i + 10] !== 450.0) continue;
        if (f[i + 13] !== 7500.0) continue;
        tuneAll.push(r.base.add(i * 4 - 0xe8).toUInt32() >>> 0);
      }
    });
    tuneBase = tuneAll.length ? tuneAll[0] : 0;
    if (tuneAll.length) {
      log('tuning struct(s): ' + tuneAll.map(function (b) { return '0x' + b.toString(16); }).join(' '));
    }
    return tuneBase;
  }
  try {
    var tuneHook = Interceptor.attach(ptr(0x6f2cbd), { onEnter: function () {
      if (!tuneBase) {
        tuneBase = this.context.esi.toUInt32() >>> 0;
        log('tuning block at 0x' + tuneBase.toString(16) + ' (captured during registration)');
        try { tuneHook.detach(); } catch (e) { }
      }
    }});
  } catch (e) { }

  /* ---------- `world`: find every static prop in the level and switch it off ----------
     Static props are ZSTDOBJ (vtable 0x7785e4). We find them by scanning rw- memory for that vtable
     pointer and verifying the ZGEOM<->base-geom back-link (*(zg+4)==bg && *(bg+0x60)==zg), the same
     check tlFindTable uses. Position lives at bg+0x24.
     Hiding: vtable slot 21 is ZGEOM::Activate(bool) — CONFIRMED by trial (Display/Hide at 39/40/41 lost
     the fight with the engine, Activate sticks). Mini Ninjas' ZGEOM vtable is shifted -1 vs retail
     Hitman after ~slot 38, so ReHitman slot numbers don't transfer past that point.
     The scan is frame-incremental (4 regions/frame) because doing ~400MB synchronously on the render
     thread froze the game. */
  var WORLD_VT_STDOBJ = 0x7785e4;
  var worldHideSlot = 21;                 // ZGEOM::Activate(bool)
  var worldFound = [];                    // last scan result: [{zg,bg,p:[x,y,z]}]
  var worldHidden = [];                   // what we switched off, for `world restore`
  var worldProtected = {};                // zg-string -> 1; never touched by `world clear`
  var worldScan = null, worldKeepOn = false, worldKeepIdx = 0, worldFoundMode = 'std', worldAutoScan = false;

  function worldU32(a, o) { try { return ptr(a).add(o).readU32() >>> 0; } catch (e) { return 0; } }
  function worldF32(a, o) { try { return ptr(a).add(o).readFloat(); } catch (e) { return NaN; } }
  function worldPlayerPos() {
    // +0x458 is the player's live world position (the base-geom route reads 0,0,0 in this build).
    try {
      var gd = ptr(0x86382c).readPointer(); if (gd.isNull()) return null;
      var pl = gd.add(0xa2c).readPointer(); if (pl.isNull()) return null;
      var p = [worldF32(pl, 0x458), worldF32(pl, 0x45c), worldF32(pl, 0x460)];
      for (var k = 0; k < 3; k++) if (!isFinite(p[k])) return null;
      if (p[0] === 0 && p[1] === 0 && p[2] === 0) return null;      // not in a level yet
      return p;
    } catch (e) { return null; }
  }
  function worldPat() {
    var by = new Uint8Array(new Uint32Array([WORLD_VT_STDOBJ]).buffer), s = '';
    for (var k = 0; k < 4; k++) s += (k ? ' ' : '') + ('0' + by[k].toString(16)).slice(-2);
    return s;
  }
  function worldScanStart(then, vtOnly) {
    if (worldScan) { pushLine('world: a scan is already running'); return; }
    var all = Process.enumerateRanges('rw-'), rs = [];
    for (var i = 0; i < all.length; i++) if (all[i].size <= 0x4000000) rs.push(all[i]);
    var vt = vtOnly || WORLD_VT_STDOBJ;
    worldScan = { rs: rs, i: 0, found: [], pat: worldDwordPat(vt), vt: vt,
                  link: !vtOnly, then: then || null };
    pushLine('world: scanning ' + rs.length + ' regions (a few seconds)...');
  }
  function worldScanTick() {
    if (!worldScan) return;
    var s = worldScan, n = 0;
    if (s.mode === 'all') worldWalkTick(s);
    else while (s.i < s.rs.length && n < 4) {
      var r = s.rs[s.i++]; n++;
      var ms; try { ms = Memory.scanSync(r.base, r.size, s.pat); } catch (e) { continue; }
      for (var j = 0; j < ms.length; j++) {
        var zg = ms[j].address;                                    // the vtable ptr sits at zg+0
        var bg = ptr(worldU32(zg, 0x4));
        if (!s.link) {                                             // geom-less class: no back-link to check
          s.found.push({ zg: zg, bg: bg.isNull() ? zg : bg, p: [0, 0, 0], vt: s.vt });
          continue;
        }
        if (bg.isNull() || worldU32(bg, 0x60) !== zg.toUInt32()) continue;
        var p = [worldF32(bg, 0x24), worldF32(bg, 0x28), worldF32(bg, 0x2c)];
        if (!isFinite(p[0]) || !isFinite(p[1]) || !isFinite(p[2])) continue;
        s.found.push({ zg: zg, bg: bg, p: p, vt: s.vt });
      }
    }
    if (s.i >= s.rs.length) {
      worldFound = s.found; worldFoundMode = s.mode || 'std'; var cb = s.then; worldScan = null;
      pushLine('world: found ' + worldFound.length +
               (s.mode === 'all' ? ' objects' : (s.link ? ' static props' : ' instance(s)')));
      if (cb) { try { cb(); } catch (e) { pushLine('world: ' + e); } }
    }
  }
  // Why a switch failed matters — silently returning false made `world hide zstdobj` report
  // "0 object(s)" for 3929 objects with no hint whether they were stale, unreachable, or threw.
  var worldFail = { mismatch: 0, nullfn: 0, threw: 0, lastErr: '' };
  function worldFailReset() { worldFail = { mismatch: 0, nullfn: 0, threw: 0, lastErr: '' }; }
  function worldFailReport(tag) {
    var n = worldFail.mismatch + worldFail.nullfn + worldFail.threw;
    if (!n) return;
    pushLine(tag + ': ' + n + ' failed — ' + worldFail.mismatch + ' vtable mismatch, ' +
             worldFail.nullfn + ' no method, ' + worldFail.threw + ' threw' +
             (worldFail.lastErr ? ' (' + worldFail.lastErr + ')' : ''));
    if (worldFail.mismatch > n / 2) {
      pushLine('  a vtable mismatch on this many objects means the list is STALE — the level reloaded');
      pushLine('  since the scan, so every recorded address is dead. Re-run `world types`.');
    }
  }
  function worldSetActive(o, on) {
    try {
      var vt = ptr(worldU32(o.zg, 0));
      var expect = o.vt || WORLD_VT_STDOBJ;
      if (vt.isNull() || vt.toUInt32() !== expect) { worldFail.mismatch++; return false; }
      var fn = ptr(worldU32(vt, worldHideSlot * 4));
      if (fn.isNull()) { worldFail.nullfn++; return false; }
      new NativeFunction(fn, 'void', ['pointer', 'int'], 'thiscall')(o.zg, on ? 1 : 0);
      return true;
    } catch (e) { worldFail.threw++; worldFail.lastErr = '' + e; return false; }
  }
  function worldWorldPos(o) {
    // Children store LOCAL offsets, so a child emitter's own position is meaningless on its own.
    // Accumulate up the parent chain to get a real world position.
    var p = worldPos(o);
    if (!p) return null;
    var x = p[0], y = p[1], z = p[2];
    try {
      var par = ptr(worldU32(o.bg, 0x50) || 0);
      for (var i = 0; i < 8 && !par.isNull(); i++) {
        x += worldF32(par, 0x24); y += worldF32(par, 0x28); z += worldF32(par, 0x2c);
        par = ptr(worldU32(par, 0x50) || 0);
      }
    } catch (e) { }
    if (!isFinite(x) || !isFinite(y) || !isFinite(z)) return null;
    return [x, y, z];
  }
  function worldInRoom(o) {
    // Is this object part of the LEVEL, or attached to a spell/projectile/actor?
    // Position alone does not tell you: most level emitters are CHILDREN of props and therefore store
    // LOCAL offsets near the origin, exactly like an effect attached to a projectile (1250 of C02's
    // 1387 emitters looked "local" that way). Walk the parent chain instead -- level content ends at
    // a ZROOM, attached effects do not.
    try {
      var p = ptr(worldU32(o.bg, 0x50) || 0);
      for (var i = 0; i < 8 && !p.isNull(); i++) {
        var ex = ptr(worldU32(p, 0x60) || 0);
        if (!ex.isNull() && worldU32(ex, 0) === TL_VT_ROOM) return true;
        p = ptr(worldU32(p, 0x50) || 0);
      }
    } catch (e) { }
    return false;
  }
  function worldKeepTick() {
    // The engine re-activates props as you move (streaming/visibility), so re-apply in slices.
    if (!worldKeepOn || !worldHidden.length) return;
    for (var n = 0; n < 250; n++) {
      if (worldKeepIdx >= worldHidden.length) worldKeepIdx = 0;
      worldSetActive(worldHidden[worldKeepIdx++], false);
    }
  }
  function worldPos(o) {
    // Read live rather than trusting the scan snapshot, and try both homes: static props keep the
    // position at bg+0x24, while actors leave that zeroed and use zg+0x458 (same as the player).
    var a = [worldF32(o.bg, 0x24), worldF32(o.bg, 0x28), worldF32(o.bg, 0x2c)];
    if (isFinite(a[0]) && isFinite(a[1]) && isFinite(a[2]) && (a[0] || a[1] || a[2])) return a;
    var b = [worldF32(o.zg, 0x458), worldF32(o.zg, 0x45c), worldF32(o.zg, 0x460)];
    if (isFinite(b[0]) && isFinite(b[1]) && isFinite(b[2]) && (b[0] || b[1] || b[2])) return b;
    return null;
  }
  function worldUnhide(map) {
    // `world show` must drop objects from the re-apply list too, or worldKeepTick switches them
    // straight back off — that is the "visible for a split second, then gone" flicker.
    var keep = [];
    for (var i = 0; i < worldHidden.length; i++) {
      if (!map[worldHidden[i].zg.toString()]) keep.push(worldHidden[i]);
    }
    worldHidden = keep;
    worldKeepIdx = 0;
    if (!worldHidden.length) worldKeepOn = false;
  }
  function worldHiddenSet() {
    var m = {};
    for (var i = 0; i < worldHidden.length; i++) m[worldHidden[i].zg.toString()] = 1;
    return m;
  }
  function worldNearest(list, n) {
    var me = worldPlayerPos(); if (!me) return [];
    var scored = [];
    for (var i = 0; i < list.length; i++) {
      var o = list[i], p = worldPos(o);
      if (!p) continue;                                          // never placed / not in the level
      var dx = p[0] - me[0], dy = p[1] - me[1], dz = p[2] - me[2];
      scored.push({ o: o, p: p, d: Math.sqrt(dx * dx + dy * dy + dz * dz) });
    }
    scored.sort(function (a, b) { return a.d - b.d; });
    return scored.slice(0, n);
  }
  function worldSpawnTable(at, atPrim, atBounds, atCentre, noDyn) {
    // Same sequence as Tools/dyn_collision2.py (the one that produced a solid second table), but the
    // destination is the live player position. MUST NOT run on the render thread: the clone path trips
    // debug INT3s, and an INT3 on the game thread kills the process, while on Frida's own thread it is
    // just a catchable JS exception. The caller defers us via setTimeout for exactly that reason.
    var tbg = tlFindTable() || tlFindDonor();
    if (!tbg) { pushLine('spawn: no static prop found to clone — is a level loaded?'); return; }
    var tzg = ptr(tlU32(tbg, 0x60));
    var pbg = ptr(tlU32(tbg, 0x50)), room = ptr(tlU32(pbg, 0x60));
    if (room.isNull() || tlU32(room, 0) !== TL_VT_ROOM) { pushLine('world spawn: table has no room'); return; }
    var g = tlU32(0x863810, 0), p1 = tlU32(g, 0xa8), mainRoom = tlU32(p1, 0x98);
    var me = worldPlayerPos(), np;
    if (at) {
      np = at;                                                     // explicit world position from the caller
      pushLine('spawn: at ' + np.map(function (v) { return v.toFixed(0); }).join(', '));
    } else {
      if (!me) { pushLine('spawn: player position reads 0,0,0 — load the level first'); return; }
      np = [me[0] + 120.0, me[1] + 40.0, me[2]];                   // in front / above so it is not inside Hiro
      pushLine('spawn: player at ' + me.map(function (v) { return v.toFixed(0); }).join(',') +
               ' -> ' + np.map(function (v) { return v.toFixed(0); }).join(','));
    }
    var pos = Memory.alloc(12);
    pos.writeByteArray(Array.prototype.slice.call(new Uint8Array(new Float32Array(np).buffer)));
    var name = Memory.allocUtf8String('hiro_table');
    var ret;
    try {
      var Dup = new NativeFunction(ptr(tlU32(ptr(tlU32(tzg, 0)), 79 * 4)), 'pointer',
        ['pointer', 'pointer', 'pointer', 'pointer', 'pointer', 'int'], 'thiscall');
      ret = Dup(tzg, room, tbg, pos, name, 1);
    } catch (e) { pushLine('world spawn: DuplicateInit threw ' + e); return; }
    if (!ret || ret.isNull()) { pushLine('world spawn: clone failed (null)'); return; }
    var cbg = ptr(tlU32(ret, 0x4));
    if (atPrim) {
      // PrimId (bg+0x68) drives BOTH the rendered mesh and the collision. Written after the clone
      // is already live it needs a device reset to show; written here, before the geom joins the
      // dynamic tree, the clone is built with it from the start.
      try {
        var wasPrim = tlU32(cbg, 0x68);
        cbg.add(0x68).writeU32(atPrim);
        pushLine('spawn: PrimId ' + wasPrim + ' -> ' + atPrim + ' (set before registration)');
        // DuplicateInit copies the DONOR's m_vCen/m_vSize, and changing the PrimId does not recompute
        // them -- so the clone keeps the donor's bounds while rendering and colliding with our mesh.
        // With a donor 16 units tall and a 96-unit-tall custom box, standing on top puts the player
        // ~80 units ABOVE the registered volume: the sides still block (they sit inside the donor
        // box) but the broad phase never finds the top, so there is no ground contact and the fall
        // animation runs forever. Recompute from the new prim's own bbox, which the loaded prim
        // header carries at words 8..13 (PrimTable[id] = *(0x8b2798 + id*4)).
        try {
          var ph = tlU32(0x8b2798 + atPrim * 4, 0);
          if (ph) {
            var bb = [];
            for (var q = 0; q < 6; q++) bb.push(tlF32(ph, 0x20 + q * 4));
            var ok = true;
            for (var q = 0; q < 6; q++) if (!isFinite(bb[q])) ok = false;
            if (ok && bb[3] > bb[0] && bb[4] > bb[1] && bb[5] > bb[2]) {
              var cen = [(bb[0] + bb[3]) / 2, (bb[1] + bb[4]) / 2, (bb[2] + bb[5]) / 2];
              var hx = (bb[3] - bb[0]) / 2, hy = (bb[4] - bb[1]) / 2, hz = (bb[5] - bb[2]) / 2;
              var oc = [tlF32(cbg, 0x30), tlF32(cbg, 0x34), tlF32(cbg, 0x38)];
              var os = [tlF32(cbg, 0x40), tlF32(cbg, 0x44), tlF32(cbg, 0x48)];
              cbg.add(0x30).writeFloat(cen[0]); cbg.add(0x34).writeFloat(cen[1]);
              cbg.add(0x38).writeFloat(cen[2]);
              cbg.add(0x40).writeFloat(hx); cbg.add(0x44).writeFloat(hy);
              cbg.add(0x48).writeFloat(hz);
              cbg.add(0x4c).writeFloat(Math.sqrt(hx * hx + hy * hy + hz * hz));
              pushLine('spawn: bounds from prim ' + atPrim + ': centre (' +
                       oc.map(function (v) { return v.toFixed(1); }).join(',') + ') -> (' +
                       cen.map(function (v) { return v.toFixed(1); }).join(',') + ')  size (' +
                       os.map(function (v) { return v.toFixed(1); }).join(',') + ') -> (' +
                       [hx, hy, hz].map(function (v) { return v.toFixed(1); }).join(',') + ')');
            }
          }
        } catch (e) { pushLine('spawn: prim bbox read failed ' + e); }
      } catch (e) { pushLine('spawn: PrimId write failed ' + e); }
    }
    worldProtected[ret.toString()] = 1;                            // survives `world clear`
    worldLastSpawnBg = cbg;                                        // `world prim` acts on this
    if (atBounds) {
      // The custom mesh renders but keeps the ORIGINAL prop's collision, so collision is not driven
      // by the prim or the prim header's bbox (both were changed; collision did not move). base geom
      // +0x40/+0x44 are half-extents and +0x4c a bounding radius (CalcCenSize): sqrt(2)*18.3 = 25.9
      // vs the 26.9 stored on one prop, and 444.6 -> 629.7 on another. Write them and see.
      try {
        // Measured from AddDynamicGeom (0x510f10): it reads exactly three vec3s off the base geom —
        //   0x42e190 -> +0x24/28/2c  position
        //   0x42e160 -> +0x30/34/38  centre
        //   0x42e130 -> +0x40/44/48  SIZE      <- the collision extents
        // The first attempt wrote hz into +0x44 (which is Y), never wrote +0x48, and wrote +0x4c,
        // which AddDynamicGeom does not read at all. Hence "collision didn't change".
        var o = [tlF32(cbg, 0x40), tlF32(cbg, 0x44), tlF32(cbg, 0x48)];
        cbg.add(0x40).writeFloat(atBounds[0]);
        cbg.add(0x44).writeFloat(atBounds[1]);
        cbg.add(0x48).writeFloat(atBounds[2]);
        pushLine('spawn: size (' + o.map(function (v) { return v.toFixed(1); }).join(', ') +
                 ') -> (' + atBounds.join(', ') + ')');
        // +0x4c is the bounding SPHERE, and it is the diagonal of the half-extents:
        // sqrt(25^2 + 47.9^2 + 25^2) = 59.5 vs the 60.6 the table actually stores. Writing the box
        // but leaving the sphere means a broad-phase sphere reject still gates the object at the
        // ORIGINAL ~60 units, which is table-sized — exactly the "collision didn't change" symptom.
        var oR = tlF32(cbg, 0x4c);
        var nR = Math.sqrt(atBounds[0] * atBounds[0] + atBounds[1] * atBounds[1] +
                           atBounds[2] * atBounds[2]);
        cbg.add(0x4c).writeFloat(nR);
        pushLine('spawn: radius ' + oR.toFixed(1) + ' -> ' + nR.toFixed(1));
      } catch (e) { pushLine('spawn: bounds write failed ' + e); }
    }
    if (atCentre) {
      // AddDynamicGeom reads +0x30/34/38 as the LOCAL centre of the box. The table stores
      // (0.1, 47.8, -18.5): centred half its height up, so it rests on the spawn point rather than
      // being half-buried. A taller custom box needs its own centre or it sinks into the ground.
      try {
        var oc = [tlF32(cbg, 0x30), tlF32(cbg, 0x34), tlF32(cbg, 0x38)];
        cbg.add(0x30).writeFloat(atCentre[0]);
        cbg.add(0x34).writeFloat(atCentre[1]);
        cbg.add(0x38).writeFloat(atCentre[2]);
        pushLine('spawn: centre (' + oc.map(function (v) { return v.toFixed(1); }).join(', ') +
                 ') -> (' + atCentre.join(', ') + ')');
      } catch (e) { pushLine('spawn: centre write failed ' + e); }
    }
    pushLine('world spawn: clone ok zg=' + ret + ' (protected)');
    if (noDyn) {
      /* RENDER-ONLY. AddDynamicGeom indexes the clone in the room's dynamic quadtree BY ITS
         POSITION, so a body that is then moved every tick leaves a stale node there and the
         player's next query walks it -- which killed both copies seconds after the first body
         appeared. A remote player's body only has to be drawn. */
      pushLine('world spawn: render-only clone, not registered for collision');
      return;
    }
    var mr = ptr(mainRoom);
    // CreateDynamicTrees (0x5125b0) opens with two asserts on the ROOM, either of which is an INT3
    // that Frida surfaces as "breakpoint triggered":
    //   0x5125de  int3 if byte [room+0x69] == 0   -- no dynamic container
    //   0x5125e5  int3 if dword [room+0x64] != 0  -- trees ALREADY built
    // Print both around every step so a failure says which one, instead of guessing.
    function dynState(tag) {
      pushLine('  dyn[' + tag + '] +0x64=0x' + tlU32(mr, 0x64).toString(16) +
               ' +0x69=' + mr.add(0x69).readU8());
    }
    // The room already has its trees (+0x64 is non-zero at level load), so CreateDynamicTrees would
    // always hit its "trees already built" assert at 0x5125e5. AddDynamicGeom adds into the existing
    // tree regardless, which is why collision works anyway -- so only build when there is none.
    dynState('before');
    try {
      mr.add(0x69).writeU8(0);
      new NativeFunction(ptr(TL_MAKE_DYN), 'void', ['pointer', 'int'], 'thiscall')(mr, 1);
    } catch (e) { pushLine('world spawn: MakeDynamicContainer ' + e); }
    dynState('after MakeDyn');
    if (tlU32(mr, 0x64) === 0) {
      try { new NativeFunction(ptr(TL_CREATE_DYN), 'void', ['pointer'], 'thiscall')(mr); }
      catch (e) { pushLine('world spawn: CreateDynamicTrees ' + e); }
    } else {
      pushLine('  dyn: room already has trees — CreateDynamicTrees skipped (not an error)');
    }
    dynState('after CreateTrees');
    if (tlU32(cbg, 0x3c) === 0) ptr(cbg).add(0x3c).writeU32(1);
    try {
      var r = new NativeFunction(ptr(TL_ADD_DYN), 'pointer', ['pointer', 'pointer'], 'thiscall')(mr, cbg);
      pushLine('world spawn: solid table spawned (AddDynamicGeom ret=' + r + ')');
      // Record the platform's TOP surface so `level blank` can put the spawn point on it. The clone
      // stores a local centre (+0x30/34/38) and half-extents (+0x40/44/48); the top in world space is
      // the object's own position plus centre.y plus half-extent.y.
      try {
        spawnLastPlatform = {
          x: tlF32(cbg, 0x24), y: tlF32(cbg, 0x28), z: tlF32(cbg, 0x2c),
          topY: tlF32(cbg, 0x28) + tlF32(cbg, 0x34) + tlF32(cbg, 0x44)
        };
      } catch (e) { spawnLastPlatform = null; }
      // Did our size write survive? ZSTDOBJ::CalcCenSize recomputes centre/size from the prim, so if
      // anything calls it during registration our values are silently replaced — which would look
      // exactly like "collision didn't change" even though the right fields were written.
      pushLine('spawn: size after registration (' +
               [0x40, 0x44, 0x48].map(function (o) { return tlF32(cbg, o).toFixed(1); }).join(', ') +
               ')  centre (' + [0x30, 0x34, 0x38].map(function (o) { return tlF32(cbg, o).toFixed(1); }).join(', ') + ')');
    } catch (e) { pushLine('world spawn: AddDynamicGeom ' + e); }
  }
  /* Generic object discovery. `world count` only finds ZSTDOBJ (static props); animals, villagers and
     recipe plants are other ZGEOM subclasses with their own vtables, so we can't pattern-scan for one
     known value. Instead we walk rw- memory as raw dwords, keep any that points into ninja.exe's
     read-only data (i.e. could be a vtable), and confirm with the ZGEOM back-link — which is selective
     enough that false positives are effectively zero. Each surviving vtable is then named through MSVC
     RTTI (vtable-4 -> CompleteObjectLocator -> TypeDescriptor -> mangled name), which is what turns a
     bare address into "ZSTDOBJ" / "ZFFActor" / etc.
     Budgeted at 2MB/frame for the same reason the other scan is: a synchronous pass froze the game. */
  var worldClsCache = {};
  var worldLastSpawnBg = null;      // base geom of the most recent `spawn`, for `world prim`
  function worldRtti(vt) {
    if (worldClsCache[vt] !== undefined) return worldClsCache[vt];
    var nm = null;
    try {
      var col = ptr(vt).sub(4).readU32();                       // _RTTICompleteObjectLocator*
      if (col > 0x400000) {
        var td = ptr(col).add(0xc).readU32();                   // ->pTypeDescriptor
        if (td > 0x400000) {
          var s = ptr(td).add(8).readCString();                 // ->name, e.g. ".?AVZSTDOBJ@@"
          if (s && s.charAt(0) === '.') nm = s.replace(/^\.\?AV/, '').replace(/@@$/, '');
        }
      }
    } catch (e) {}
    worldClsCache[vt] = nm;
    return nm;
  }
  function worldLabel(o) { return worldRtti(o.vt) || ('0x' + o.vt.toString(16)); }
  function worldPlayerZg() {
    try {
      var gd = ptr(0x86382c).readPointer(); if (gd.isNull()) return 0;
      var pl = gd.add(0xa2c).readPointer(); return pl.isNull() ? 0 : pl.toUInt32();
    } catch (e) { return 0; }
  }
  // What `world empty` switches off — an explicit list of CONTENT classes, not "everything except a
  // denylist". The denylist version blanked the screen to clear-colour: it also took ZGROUP, and groups
  // are scene-graph parents, so switching one off takes its whole subtree with it — terrain, skybox and
  // Hiro included. Deliberately absent, and why:
  //   ZGROUP      scene-graph parents (see above) — hide the specific one next to an actor by address
  //   ZOMNILIGHT/ZSPOTLIGHT   the level goes black without them, so what remains isn't visible
  //   ZCHAROBJ    the player's character object
  //   ZLNKOBJ/ZIKLNKOBJ/ZBOUND   link + bound objects other entities hang off
  //   ZFFItemWeapon   Hiro's sword is one, and it carries a STALE world position from where it was
  //     placed at load, so it looks like level content to every position rule. The sweep only ever
  //     found one weapon worth hiding, so sparing the class costs at most one visible object and
  //     is a far better trade. `world hide zffitemweapon` still switches them off on request.
  //   ZEditorSpline/ZSHAPE/ZLINEOBJ   invisible helpers; one of them was taking the pause menu's
  //     text with it, and hiding them empties nothing you can see, so they stay out. ZBoxPrimitive
  //     was in that group and is now back IN the list: tested clean, and the trigger volumes are
  //     worth removing because the camera-lock box at C01's spawn still steers the player.
  // ZParticleEmitter is NOT here. Spells draw their effects from the LEVEL's own emitter set, so no
  // blanket rule separates them -- name (all Emitter##), position (level emitters are children of
  // props, so also local), and parent chain (both end at a ZROOM) were each tried and each killed the
  // fireball. Use `world fx near <radius>` to switch off ambient emitters around you instead.
  // ZTrailObj and ZCloth are deliberately ABSENT. scratchpad/probe_sweeppath.py dumped the scene path
  // of every object in these classes: all 174 ZTrailObj belong to projectiles (FireBall_LavaStone_01,
  // Arrow_Ninja_01, Arrow_Ninja_Fire_01, Meteor_Projectile_01) and NONE is under Locations/, while both
  // ZCloth are AI!Allies!Hero!Hero_01 -- Hiro's own cloth. Sweeping them is what makes the fireball
  // invisible until impact and Shun's arrows vanish. There is no level content in either class to lose.
  var WORLD_EMPTY_CLS = /^(ZSTDOBJ|ZFFActor|ZFFItem|ZFFItemAmmo|ZScatterObj|ZBulletMarks|ZSNDOBJ|ZBoxPrimitive|ZBackdrop)$/i;
  var WORLD_LOCAL_R2 = 500 * 500;      // a position this near the origin is local-space, not world
  var WORLD_CARRY_CLS = /^(ZFFItem|ZCloth)/i;   // classes Hiro's attached gear can be
  var WORLD_CARRY_R2 = 300 * 300;      // ...within this of the player = carried, not scenery
  function worldAttachedToPlayer(o) {
    var pz = worldPlayerZg(); if (!pz) return false;
    var bg = o.bg;
    for (var i = 0; i < 8 && bg && !bg.isNull(); i++) {
      if (worldU32(bg, 0x60) === pz) return true;                // this geom belongs to the player
      var up = worldU32(bg, 0x50);                               // -> parent base geom
      if (!up) return false;
      bg = ptr(up);
    }
    return false;
  }
  // WHICH emitters belong to the level, and which to a spell? Emitter names cannot tell them apart
  // (every one is Emitter## / deactivateEmitter##) and neither can position. The PARENT CHAIN can:
  // walking bg+0x50 and reading each name at +0x6c yields the scene path an emitter was loaded from,
  // and the two populations sit in different zips --
  //   level scenery : "C02_Bamboo_RuinedVillage_BurningHouses < C02_Bamboo_RuinedVillage
  //                    < Locations/C02/C02_LeavingHome_Locations.zip < ROOT"
  //   spell / gear  : "KujiMagic_Fireball_Conjure_Start < CloneGroup_AllLevels/KujiMagicEffects.zip/... < ROOT"
  //                   "Fireball_Projectile_01 < Projectile < AllLevels/equipment.zip < ... < ROOT"
  // So: anything reached through Locations/ or CutScenes/ is level content and may be switched off;
  // everything else (CloneGroup_*, AllLevels/*, and the bare pooled roots) is gameplay and must live.
  var WORLD_FX_LEVEL = /^(Locations|CutScenes)\//i;   // tested per path COMPONENT, not the joined string
  // ...except the gameplay pools the level happens to parent under its own location group
  // (Samurai_Small_Die_02, Tengu_Puff_01, Sword_Metal_Impact all show up there).
  var WORLD_FX_POOL = /Die|Impact|Puff|Splash|Wake|Deflect|Breaking|Blood/i;
  function worldFxPath(o) {
    var parts = [];
    try {
      var np = worldU32(o.bg, 0x6c);
      parts.push(np ? ptr(np).readCString() : null);
      var par = ptr(worldU32(o.bg, 0x50) || 0);
      for (var i = 0; i < 6 && !par.isNull(); i++) {
        var pn = worldU32(par, 0x6c);
        parts.push(pn ? ptr(pn).readCString() : null);
        par = ptr(worldU32(par, 0x50) || 0);
      }
    } catch (e) { }
    return parts;
  }
  // True only for emitters the LEVEL placed. Everything else is left alone, which is what keeps the
  // fireball, Suzume's sunrays and Shun's arrows drawing after a sweep.
  function worldIsLevelFx(o) {
    var parts = worldFxPath(o), fromLevel = false;
    for (var i = 0; i < parts.length; i++) {
      if (parts[i] && WORLD_FX_LEVEL.test(parts[i])) { fromLevel = true; break; }
    }
    if (!fromLevel) return false;
    if (parts[0] && WORLD_FX_POOL.test(parts[0])) return false;
    return true;
  }
  // Gameplay content, by scene path (same walk as worldIsLevelFx). The level's own props and actors
  // sit under Locations/ or AI!Enemies!, while spell meshes, projectile parts, death effects and
  // Hiro's followers come from the shared effect zips. Sweeping ZSTDOBJ took the fireball's and
  // arrows' effect meshes with it; this spares them without sparing scenery.
  var WORLD_GAMEPLAY_PATH =
    /CloneGroup_|Kuji|Impacts\.zip|DieEffects|Effects\.zip|equipment\.zip|Projectile|Arrow_|FireBall_|Fireball_|Meteor_|Shrapnel|Blizzard_|FireWork|AI!Allies!Hero/i;
  // ^ AI!Allies!Hero, NOT AI!Allies!. The broad form also spared AI!Allies!Tengu_Wandering_Village,
  // Npc_Villagers, Suzume and Futo -- that is the tengu that kept standing there after a sweep.
  // It only ever existed to save Hiro's cloth, and ZCloth is no longer swept at all.
  function worldIsGameplay(o) {
    var parts = worldFxPath(o);
    for (var i = 0; i < parts.length; i++) {
      if (parts[i] && WORLD_GAMEPLAY_PATH.test(parts[i])) return true;
    }
    return false;
  }
  /* ---------- `spawn point`: where the player starts ----------
     Two dead ends worth not repeating:
       1. The CHECKPOINT route. Proto PDB gives ZCheckPointSave::GetStartPos, and each checkpoint
          really does hold +0x34 -> Arrow_MeditationSpot. But writing that moves nothing: retail
          ZCheckPointSave::CheckPointLoad (0x67b410) only deserialises bytes out of a
          ZCheckPointBuffer -- the respawn position is SERIALISED, not read from the scene. Restart
          position is therefore not settable by editing scene objects. (`set checkpoint` is a
          separate job for later.)
       2. Matching proto code against retail to find non-virtual functions like
          ZFFPlayer::BeamToPosition. Impossible: the proto is the Xbox 360 build -- PowerPC, image
          base 0x82000000, .pdata/.XBMOVIE sections. Only vtable SLOT INDICES carry over (layout is
          architecture-independent), which is what Tools/map_vtable.py exploits. Never try to match
          instructions between them.
     What works: the player's authoritative position is *(player+0x1ac) + 0x2a8. Writing +0x458 does
     nothing because that is the engine's recomputed OUTPUT; this is the copy it computes FROM.
     Proven by writing +250 Y and watching +0x458 follow (scratchpad/probe_poswrite.py) -- four other
     candidates holding the same float triple did nothing, so the check matters. */
  /* Moving the player: ZFFPlayer::BeamToPosition(const float pos[3], const float dir[3]) @0x5c5250.
     Found WITHOUT code matching (impossible -- the proto is PowerPC): CTeleportTrigger::FrameUpdate
     (vtable slot 25, 0x698000) calls the teleport body at 0x697e00, which ends with
         lea ecx,[esp+0xc]   ; dir[3]      push
         lea edx,[esp+0x1c]  ; pos[3]      push
         mov ecx, ebp        ; the player (*(*0x86382c + 0xa2c))
         call 0x5c5250
     two float-pointer args, thiscall on the player -- matching the proto signature
     ?BeamToPosition@ZFFPlayer@@QAAXQAM0@Z. Locating a non-virtual method through a caller you CAN
     map is the general trick; map_vtable.py gets you the caller, the disassembly gets you the rest.

     Everything else was tried and is wrong:
       - writing player+0x458            : that is the recomputed OUTPUT, does nothing
       - writing any of 10 other copies  : none stick (holding the value proves nothing)
       - ZGEOM::SetWorldPosition slot 32 : moves the GEOM without resetting movement state, so the
                                           character controller turns the displacement into velocity
                                           -- the camera flew out of the level
       - ZGEOM::SetPosition   slot 30    : local position, does not move him
       - ZGEOM::SetMatPos     slot 31    : CRASHED the game, do not call
     ⚠ Test position writes HORIZONTALLY and re-read ~1s later. Y is snapped to ground, and a
     mid-air player makes a broken offset look like it worked -- that mistake cost several rounds. */
  var SPAWN_BEAM = 0x5c5250;
  var spawnPoint = null;                         // [x, y, z] or null
  var spawnLastPlayer = 0;                       // to notice a level (re)load
  function spawnPosRead() {
    var pl = ninjaPlayer(); if (!pl) return null;
    try {
      return [worldF32(pl, 0x458), worldF32(pl, 0x45c), worldF32(pl, 0x460)];
    } catch (e) { return null; }
  }
  /* ALWAYS deferred to Frida's own thread with setTimeout(.., 0).
     Console commands run inside EndScene, i.e. the RENDER thread. `spawn point go` called
     BeamToPosition from there and killed the process -- the same hazard the clone/spawn path already
     documents: a fault on the render thread takes the process down instead of throwing. The load-time
     path happened to be safe because it already ran on a timer. */
  function spawnPosWrite(x, y, z) {
    var pl = ninjaPlayer(); if (!pl) return false;
    setTimeout(function () { spawnBeamNow(x, y, z); }, 0);
    return true;
  }
  function spawnBeamNow(x, y, z) {
    var pl = ninjaPlayer(); if (!pl) return false;
    try {
      var pos = Memory.alloc(16), dir = Memory.alloc(16);
      pos.writeFloat(x); pos.add(4).writeFloat(y); pos.add(8).writeFloat(z); pos.add(12).writeFloat(0);
      dir.writeFloat(0); dir.add(4).writeFloat(0); dir.add(8).writeFloat(1); dir.add(12).writeFloat(0);
      // ARGUMENT ORDER: (dir, pos) -- the POSITION IS THE SECOND ARG. Traced through the prologue:
      //   sub esp,0xc / push esi / push edi / push eax  -> arg1 esp+0x1c, arg2 esp+0x20
      //   call 0x4f9430 (ret 4)                         -> arg1 esp+0x18, arg2 esp+0x1c
      //   mov edi,[esp+0x1c]        ; edi = ARG 2
      //   fld [edi] / [edi+4] / [edi+8] -> fstp [esi+0x107a8/ac/b0]   (the player's position)
      // Passing them the other way round beamed the player to (0,0,1) -- the world origin -- and
      // crashed the game. `ret 8` confirms exactly two arguments.
      new NativeFunction(dcva(SPAWN_BEAM), 'void', ['pointer', 'pointer', 'pointer'], 'thiscall')(pl, dir, pos);
      return true;
    } catch (e) { return false; }
  }
  /* Apply the spawn point when a level (re)loads.
     A changed player POINTER alone is not a reliable load signal -- on a checkpoint restart the game
     reuses the same ZFFPlayer, so the pointer never changes and nothing fired. Watch the main ROOM
     as well (it is rebuilt per level load), and treat a big unexplained jump in position as a load
     too, which covers a restart that reuses both.
     One write is also not enough: the game places the player itself DURING the load, after we would
     have written. So once a load is seen, re-apply over a short window and stop -- long enough to win
     the race, short enough that you can still walk away afterwards. */
  var spawnLastRoom = 0, spawnArmed = 0;
  /* Applying the spawn point: ONCE, then one correction. NOT on a timer.
     Writing it every tick through a 2.5s window called SetWorldPosition ~25 times; the player flew
     to the point, accelerated, teleported around and the game crashed. Repeated placement fights the
     character physics -- place him once and leave him alone.
     The correction exists because the position we READ (player+0x458) and the one SetWorldPosition
     takes are not the same reference: applying a point captured from +0x458 put the player slightly
     UNDER the terrain, camera inside the ground. Rather than hard-code a fudge, place him, read
     where he actually ended up, and if it is off by more than a little, place him once more with the
     error mirrored. Self-calibrating, and still only two calls. */
  /* Place, then VERIFY and retry a bounded number of times.
     A single placement loses: the game finishes its own restart placement after ours, so the player
     ends up back at the level's original spawn. A continuous timer is not the answer either -- writing
     every 100ms made him fly, accelerate and crash. So: place, wait, check where he actually is, and
     only place again if the engine moved him. At most SPAWN_TRIES attempts, ~700ms apart, and it
     stops as soon as he is where he should be. The same check absorbs the reference mismatch between
     the position we READ (player+0x458) and the one BeamToPosition takes. */
  /* Timing here is DELIBERATELY conservative -- this is the configuration the author confirmed working.
     Placing instantly on a level restart crashed the game twice: the player object exists before the
     level is usable, so BeamToPosition ran against a half-initialised player. A readiness gate
     (valid room + non-zero position, stable for 3 polls) did NOT fix it either -- whatever the engine
     is still doing is not visible in those fields. So: wait a fixed SPAWN_DELAY_MS, then place, then
     verify and retry.
     Do not "optimise" this to fire sooner without testing a level restart specifically. */
  var SPAWN_TRIES = 4, SPAWN_NEAR = 150, SPAWN_RETRY_MS = 700, SPAWN_DELAY_MS = 400;
  var spawnLastPlatform = null;              // set by worldSpawnTable, used by `level blank`
  function spawnApply(tag, attempt) {
    if (!spawnPoint) return;
    attempt = attempt || 1;
    var t = spawnPoint;
    var got = spawnPosRead();
    if (got) {                                       // already there? nothing to do
      var ddx = t[0] - got[0], ddy = t[1] - got[1], ddz = t[2] - got[2];
      if (ddx * ddx + ddy * ddy + ddz * ddz < SPAWN_NEAR * SPAWN_NEAR) {
        if (attempt > 1) pushLine('spawn point: in place after ' + (attempt - 1) + ' placement(s)');
        return;
      }
    }
    if (!spawnPosWrite(t[0], t[1], t[2])) return;
    if (attempt === 1) {
      pushLine('spawn point: placing you at (' +
               t.map(function (v) { return v.toFixed(0); }).join(', ') + ')' +
               (tag ? '  [' + tag + ']' : ''));
    }
    if (attempt < SPAWN_TRIES) {
      setTimeout(function () { spawnApply(tag, attempt + 1); }, SPAWN_RETRY_MS);
    } else {
      pushLine('spawn point: gave up after ' + SPAWN_TRIES + ' tries — the level keeps moving you');
    }
  }
  function spawnMainRoom() {
    try {
      var a = ptr(0x863810).readPointer(); if (a.isNull()) return 0;
      var b = a.add(0xa8).readPointer(); if (b.isNull()) return 0;
      return b.add(0x98).readPointer().toUInt32();
    } catch (e) { return 0; }
  }
  /* A checkpoint restart reuses the same ZFFPlayer AND the same room, so polling alone can miss it.
     ZFFPlayer::CheckPointLoad (vtable slot 18 @ 0x5dddd0, named via Tools/map_vtable.py) is the exact
     moment the game restores the player. Placing from inside the hook is too early -- the engine puts
     its own position back afterwards -- so wait for the load to finish, then place once. */
  try {
    Interceptor.attach(dcva(0x5dddd0), {
      onLeave: function () {
        if (!spawnPoint) return;
        setTimeout(function () { spawnApply('checkpoint'); }, SPAWN_DELAY_MS);
      }
    });
  } catch (e) { }
  setInterval(function () {
    // NOT gated on spawnPoint. It used to open with `if (!spawnPoint) return;`, which meant that
    // with no spawn point set the whole watcher bailed -- taking the custom-level auto-floor with
    // it, so an emptied level loaded with nothing under the player and no message.
    // levelCustomStr is in this guard on purpose: with no spawn point set, the watcher used to bail
    // on its first line and the baked platform never got registered for collision. That is the SECOND
    // time this early-out silently disabled a feature -- anything the watcher drives must be listed.
    if (!spawnPoint && !customLevelPending && !levelCustomStr) return;
    var pl = ninjaPlayer();
    if (!pl) {
      // Level unloaded: forget everything about the old one. platformBg points at a FREED object and
      // solidifiedFor still says "done", so without this the platform kept its collision on the
      // first load and lost it on every reload -- the room's dynamic tree is rebuilt each time.
      spawnLastPlayer = 0; spawnLastRoom = 0; solidifiedFor = 0; platformBg = 0; freeDonorBg = 0;
      solidWhined = 0;
      mpPrimBg = {}; mpPrimSeen = {};   // the old level's geoms are freed with it
      mpActorCache = null; mpBeamQueue = [];   // and so are the actors freeDonorBg = 0;
      solidReported = 0; solidTimed = 0; spawnLevelAt = 0;
    solidCaught = {}; solidDone = {};      // those geoms are freed with the old level
      return;
    }
    var cur = pl.toUInt32(), room = spawnMainRoom();
    if (!spawnLevelAt) spawnLevelAt = Date.now();
    // WHEN the ground became solid, relative to the player appearing. The jump at the start of
    // a custom level is this gap, so it is worth one line in the log rather than a guess.
    if (spawnLevelAt && !solidTimed) {
      var want = 0, done = 0;
      for (var tp in solidCaught) { want += solidCaught[tp].length; done += (solidDone[tp] || 0); }
      if (want && done >= want) {
        solidTimed = 1;
        log('solidify: ground solid ' + (Date.now() - spawnLevelAt) + 'ms after the player appeared'
            + ' (' + done + ' geom' + (done === 1 ? '' : 's') + ')');
      }
    }
    // Registering the baked platform is attempted EVERY tick until it succeeds, deliberately
    // outside the "something changed" test below. It used to live inside that branch, which updates
    // the tracking variables immediately -- so if the main room was not ready on that single tick,
    // every later tick returned early and it never retried. The hook had caught the prop and the
    // platform still ended up non-solid, with only a silent `return false` to show for it.
    if (platformBg && !solidifiedFor && solidifyBakedProp(platformPrim)) solidifiedFor = cur;
    /* SAY SO when the ground is still not solid a few seconds after the player appeared. Twice now
       a copy has come up with nothing to stand on and the only evidence was the author's word for it --
       this turns the next occurrence into a log line naming which precondition is missing. */
    if (!solidifiedFor && spawnLevelAt && Date.now() - spawnLevelAt > 3000 && !solidWhined) {
      solidWhined = 1;
      var why = [];
      if (!platformPrim) why.push('no platform prim configured');
      if (!platformBg) why.push('the load never went past a geom with prim ' + platformPrim);
      try {
        var g9 = tlU32(0x863810, 0), p9 = g9 ? tlU32(g9, 0xa8) : 0;
        var mr9 = p9 ? tlU32(p9, 0x98) : 0;
        if (!mr9) why.push('no main room yet');
        else if (tlU32(ptr(mr9), 0x64) === 0) why.push('the main room has no dynamic trees');
      } catch (e) { why.push('room read threw ' + e); }
      log('solidify: STILL NOT SOLID ' + ((Date.now() - spawnLevelAt) / 1000).toFixed(1) +
          's after the player appeared -- ' + (why.join('; ') || 'reason unknown'));
    }
    // Same treatment for every prop the editor placed. Retried each tick until the main room
    // exists, for the same reason the platform is: it is not ready on the tick the level appears.
    for (var sp in solidCaught) {
      var gs = solidCaught[sp], n = solidDone[sp] || 0;
      while (n < gs.length && solidifyGeom(gs[n], sp)) n++;
      solidDone[sp] = n;
    }
    // Say what is still missing, once, a few seconds into the level: a wanted prim the load never
    // built a geom for is a different problem from one we merely failed to register, and without
    // this the difference is invisible from the log.
    if (!solidReported && spawnLevelAt && Date.now() - spawnLevelAt > 6000) {
      solidReported = 1;
      var miss = [];
      for (var wp in solidWanted) if (!solidDone[wp] || (solidCaught[wp] && solidDone[wp] < solidCaught[wp].length)) miss.push(wp + (solidCaught[wp] ? ' (' + (solidDone[wp] || 0) + ' of ' + solidCaught[wp].length + ' registered)' : ' (no geom, CalcCenSize x' + (calcPrims[wp] || 0) + ')'));
      if (miss.length) log('solidify: still not solid: ' + miss.join(', '));
      else if (Object.keys(solidWanted).length) log('solidify: all ' + Object.keys(solidWanted).length + ' wanted prim(s) registered');
    }
    if (cur === spawnLastPlayer && room === spawnLastRoom) return;
    var why = (cur !== spawnLastPlayer ? 'player' : 'room');
    // NO "first time" guard here. It was meant to stop us firing the moment the console arms, but
    // a LEVEL RESTART nulls the player first, which zeroes the tracking -- so the guard then saw
    // 0/0 and swallowed the real load. Restart is just a level load, and it is the case that
    // matters most. Setting a spawn point cannot trigger this anyway: `spawn point` deliberately
    // leaves the tracking alone, so nothing looks changed.
    spawnLastPlayer = cur; spawnLastRoom = room;

    // NO auto-spawn here any more. It ran `spawn test_terrain2` on every custom-level load, which
    // is a RUNTIME clone: it froze the game for seconds while the collision octree was built, and it
    // is exactly the runtime dependency the file-based platform exists to remove. The platform is now
    // a real prop in the level's PRP (Tools/bake_platform.py), so nothing needs spawning.
    setTimeout(function () { spawnApply(why); }, SPAWN_DELAY_MS);
  }, 250);
  function worldIsKeeper(o) {
    if (worldIsGameplay(o)) return true;
    // Never switch off the player or the camera — that ends the test rather than emptying the level.
    if (worldProtected[o.zg.toString()]) return true;
    if (o.zg.toUInt32() === worldPlayerZg()) return true;
    var n = worldRtti(o.vt);
    if (n && /Player|Camera|Cam$/i.test(n)) return true;
    // Hiro's CAMOUFLAGE bush. Found by hooking ZNinjaKujiMagicCamouflage::Activate (0x5c2f10) and
    // reading the spell object's pointers: +0x34 is the group PC04_ALL_Leaves_01_00 and +0x38 the
    // bush itself, `Leaves_01_00`, a ZScatterObj -- a class `world empty` sweeps, which is why the
    // spell stopped showing anything. It is not a ZSTDOBJ and not a bush class, so scanning for
    // state changes never found it.
    try {
      var kn = worldU32(o.bg, 0x6c);
      if (kn) {
        var kname = ptr(kn).readCString();
        if (kname && /^(PC\d+_ALL_)?Leaves_01_00$/i.test(kname)) return true;
      }
    } catch (e) { }
    // Hiro's equipment. `world owner player` proved the bg+0x50 parent chain reaches NOTHING but the
    // player itself, so worldAttachedToPlayer cannot identify carried items — retired, not patched.
    // What is actually true of carried gear is that it moves with him, so an item sitting on top of the
    // player is his. Restricted to item classes: a radius rule applied to everything would leave a
    // bubble of un-hidden props around Hiro during a sweep.
    // Hiro's gear (sword, sheath/holster, head tie) stores a LOCAL offset relative to its attach bone,
    // NOT a world position — `world probe` showed ZCloth at [8,-0,-17] and his weapons at [0,0,0] and
    // [0,1,0] while he stood at -8527,584,22298 and real props sit in the thousands. So no proximity
    // rule can ever match them, and an exact-zero check misses them too. What identifies them is that
    // the position is local-space at all: essentially at the origin means not placed in the world, so
    // hiding it removes nothing you could see standing anywhere.
    var op = worldPos(o), cn = worldRtti(o.vt);
    var local = op && (op[0] * op[0] + op[1] * op[1] + op[2] * op[2]) < WORLD_LOCAL_R2;
    if (cn && WORLD_CARRY_CLS.test(cn)) {
      // Gear classes: no readable position at all is itself the signature of attached gear (most of
      // Hiro's ZFFItemWeapon entries read [0,0,0] in BOTH fields).
      if (!op || local) return true;
      var pp = worldPlayerPos();
      if (pp) {
        var cdx = op[0] - pp[0], cdy = op[1] - pp[1], cdz = op[2] - pp[2];
        if (cdx * cdx + cdy * cdy + cdz * cdz < WORLD_CARRY_R2) return true;
      }
      return false;
    }
    // Every other class is level content, and position tells us nothing reliable about it: plenty of
    // ZSTDOBJ store a position relative to their parent/room rather than in world coordinates, so a
    // local-space test spared 2455 of 3931 props. The local-space signal is only meaningful for the
    // gear classes above, where `world probe` actually established it.
    return false;
  }
  function worldWalkStart(then) {
    if (worldScan) { pushLine('world: a scan is already running'); return; }
    var m = Process.findModuleByName('ninja.exe');
    if (!m) { pushLine('world: ninja.exe module not found'); return; }
    var all = Process.enumerateRanges('rw-'), rs = [];
    for (var i = 0; i < all.length; i++) if (all[i].size <= 0x4000000) rs.push(all[i]);
    worldScan = { mode: 'all', rs: rs, i: 0, off: 0, found: [], then: then || null,
                  lo: m.base.add(0x300000).toUInt32(), hi: m.base.add(m.size).toUInt32() };
    pushLine('world: walking ' + rs.length + ' regions for every ZGEOM object (a few seconds)...');
  }
  function worldWalkTick(s) {
    var budget = 0x200000;                                       // 2 MB per frame
    while (budget > 0 && s.i < s.rs.length) {
      var r = s.rs[s.i];
      var take = (r.size - s.off);
      if (take > budget) take = budget;
      take = take & ~3;
      if (take <= 0) { s.i++; s.off = 0; continue; }
      var buf = null;
      try { buf = r.base.add(s.off).readByteArray(take); } catch (e) { buf = null; }
      if (buf) {
        var u = new Uint32Array(buf), base = r.base.add(s.off);
        for (var k = 0; k < u.length; k++) {
          var v = u[k];
          if (v < s.lo || v >= s.hi) continue;                   // not a ninja.exe vtable
          var zg = base.add(k * 4);
          var bg = ptr(worldU32(zg, 0x4));
          if (bg.isNull() || worldU32(bg, 0x60) !== zg.toUInt32()) continue;
          var p = [worldF32(bg, 0x24), worldF32(bg, 0x28), worldF32(bg, 0x2c)];
          if (!isFinite(p[0]) || !isFinite(p[1]) || !isFinite(p[2])) continue;
          s.found.push({ zg: zg, bg: bg, p: p, vt: v });
        }
      }
      s.off += take; budget -= take;
      if (s.off >= r.size) { s.i++; s.off = 0; }
    }
  }
  function worldDwordPat(v) {
    var by = new Uint8Array(new Uint32Array([v]).buffer), t = '';
    for (var k = 0; k < 4; k++) t += (k ? ' ' : '') + ('0' + by[k].toString(16)).slice(-2);
    return t;
  }
  var worldRttiIndex = null;
  function worldRttiScan() {
    // Index every RTTI class name in the module once, lowercased, so a class can be looked up without
    // the caller having to reproduce its exact capitalisation.
    if (worldRttiIndex) return worldRttiIndex;
    worldRttiIndex = {};
    var m = Process.findModuleByName('ninja.exe'); if (!m) return worldRttiIndex;
    var hits; try { hits = Memory.scanSync(m.base, m.size, '2e 3f 41 56'); } catch (e) { return worldRttiIndex; }
    for (var i = 0; i < hits.length; i++) {
      var a = hits[i].address, nm;
      try { nm = a.readCString(); } catch (e) { continue; }
      if (!nm || nm.length < 7 || nm.slice(-2) !== '@@') continue;
      worldRttiIndex[nm.slice(4, -2).toLowerCase()] = a;
    }
    return worldRttiIndex;
  }
  function worldVtableByName(cls) {
    // Resolve a class name to its vtable through MSVC RTTI, walking the chain backwards:
    //   ".?AV<Class>@@" string -> TypeDescriptor (string sits at td+8)
    //   -> CompleteObjectLocator (holds td at col+0xc) -> vtable (holds col at vt-4)
    // This finds classes the object scan structurally cannot, e.g. logic entities with no base geom.
    var idx = worldRttiScan();
    var sa = idx[cls.toLowerCase()];                             // RTTI names are case-sensitive, args are not
    /* THE SCRIPT CLASSES ARE NAMESPACED. ".?AVZSamurai@CPPScript@@" indexes as
       "zsamurai@cppscript", so a bare `zsamurai` found nothing -- which looked like "this level has
       no samurai" when it was only a name miss. Try the CPPScript namespace, then any key whose
       class part matches exactly, before giving up. */
    if (!sa) sa = idx[cls.toLowerCase() + '@cppscript'];
    if (!sa) {
      var wantK = cls.toLowerCase();
      for (var k in idx) {
        if (k === wantK || k.split('@')[0] === wantK) { sa = idx[k]; break; }
      }
    }
    if (!sa) return 0;
    var m = Process.findModuleByName('ninja.exe'); if (!m) return 0;
    var td = sa.sub(8);
    var cols; try { cols = Memory.scanSync(m.base, m.size, worldDwordPat(td.toUInt32())); } catch (e) { return 0; }
    for (var c = 0; c < cols.length; c++) {
      var col = cols[c].address.sub(0xc);
      var vts; try { vts = Memory.scanSync(m.base, m.size, worldDwordPat(col.toUInt32())); } catch (e) { continue; }
      if (vts.length) return vts[0].address.add(4).toUInt32();
    }
    return 0;
  }
  /* ---------- `world stub`: early-out any function, reversibly ----------
     This is the grass fix generalised. Overwriting a function's entry with `xor eax,eax; ret N` is safe
     as long as N matches what the function itself pops, so we read that from its own epilogue rather
     than assuming: scan forward to the int3 padding that ends the function, then look at the last
     instruction — `c2 imm16` (ret N) or `c3` (ret 0). Anything else, we refuse.
     Only valid for entries that push before touching the stack, which is every MSVC __thiscall/__stdcall
     prologue here. Saves the original bytes so it can be undone. */
  var worldStubs = {};
  function worldFnRet(va) {
    var a = dcva(va);
    for (var i = 0x10; i < 0x4000; i++) {
      var b0, b1;
      try { b0 = a.add(i).readU8(); b1 = a.add(i + 1).readU8(); } catch (e) { return null; }
      if (b0 !== 0xcc || b1 !== 0xcc) continue;
      var end = a.add(i);                                        // first padding byte
      try {
        if (end.sub(3).readU8() === 0xc2) return { n: end.sub(2).readU16(), at: va + i };
        if (end.sub(1).readU8() === 0xc3) return { n: 0, at: va + i };
      } catch (e) { return null; }
      return null;
    }
    return null;
  }
  function worldStubSet(va, on) {
    var key = '0x' + va.toString(16), a = dcva(va);
    if (!on) {
      var sv = worldStubs[key];
      if (!sv) { pushLine('world stub: ' + key + ' is not stubbed'); return false; }
      Memory.protect(a, sv.length, 'rwx');
      a.writeByteArray(sv);
      delete worldStubs[key];
      pushLine('world stub: restored ' + key);
      return true;
    }
    if (worldStubs[key]) { pushLine('world stub: ' + key + ' already stubbed'); return true; }
    var r = worldFnRet(va);
    if (!r) { pushLine('world stub: could not find a clean ret for ' + key + ' — refusing'); return false; }
    var put = (r.n === 0) ? [0x33, 0xc0, 0xc3]
                          : [0x33, 0xc0, 0xc2, r.n & 0xff, (r.n >> 8) & 0xff];
    var orig = new Uint8Array(a.readByteArray(put.length));
    var keep = []; for (var i = 0; i < put.length; i++) keep.push(orig[i]);
    worldStubs[key] = keep;
    Memory.protect(a, put.length, 'rwx');
    a.writeByteArray(put);
    pushLine('world stub: ' + key + ' -> xor eax,eax; ret ' + r.n + '   (fn ends 0x' + r.at.toString(16) + ')');
    return true;
  }
  function worldGroup(list) {
    var by = {}, order = [];
    for (var i = 0; i < list.length; i++) {
      var key = worldLabel(list[i]);
      if (!by[key]) { by[key] = []; order.push(key); }
      by[key].push(list[i]);
    }
    order.sort(function (a, b) { return by[b].length - by[a].length; });
    return { by: by, order: order };
  }

  /* ---------- grass / foliage ----------
     Grass and tree foliage are the scatter system, not ZGEOM objects, so `world clear` never sees them.
     Two earlier attempts here both crashed, and both for the same reason — they left the engine in a
     state it is never normally in:
       v1 hooked the per-blade sites the grass-cutter uses and sank each blade's Y to -50000. That only
          HID the blades (still built, still submitted, just under the map), and the unconditional write
          landed on non-blade data whenever those sites were reached for something else.
       v2 forced the blade-loop guard (0x4a3bc7 jbe) to always skip. But a cluster carries TWO counts:
          [ebx+0x78] gates the loop that FILLS the vertex array, and [ebx+0x74] gates the phase right
          after (0x4a3c6d: alloca sized from it, then it indexes that same array). Skipping only the
          first left phase 2 walking an unfilled array. When the engine takes that branch by itself,
          both counts are zero together — which is exactly the part I had wrong.
     v3 doesn't reach into the middle of the work at all. 0x4a38e0 and 0x4a45d0 are the two "render one
     scatter cluster" functions (they are the function starts containing both per-blade sites, and the
     cluster hooks from the old grass-cutter). Both are thiscall ending in `ret 4`, and both begin with
     `push ebp` before touching the stack, so overwriting the first 5 bytes with `xor eax,eax; ret 4`
     returns cleanly and balanced. Nothing is built, nothing is drawn, and no half-finished state can
     exist because the work never starts. Zero per-frame cost, and fully reversible. */
  var WORLD_GRASS_PATCH = [
    { va: 0x4a38e0, orig: [0x55, 0x8d, 0x6c, 0x24, 0x8c], skip: [0x33, 0xc0, 0xc2, 0x04, 0x00] },
    { va: 0x4a45d0, orig: [0x55, 0x8d, 0xac, 0x24, 0xf8], skip: [0x33, 0xc0, 0xc2, 0x04, 0x00] }
  ];
  var worldGrassOn = false;
  function worldGrassBytes(p, want) {
    // Only ever write when the site currently holds the exact byte string we expect to replace — a
    // mismatch means we are looking at the wrong address, and writing there is how you corrupt a game.
    var a = dcva(p.va), n = p.orig.length;
    var target = want ? p.skip : p.orig, from = want ? p.orig : p.skip;
    var u = new Uint8Array(a.readByteArray(n)), isTarget = true, isFrom = true;
    for (var i = 0; i < n; i++) {
      if (u[i] !== target[i]) isTarget = false;
      if (u[i] !== from[i]) isFrom = false;
    }
    if (isTarget) return true;                                   // already in the state we want
    if (!isFrom) {
      pushLine('world grass: 0x' + p.va.toString(16) + ' has unexpected bytes — not touching it');
      return false;
    }
    Memory.protect(a, n, 'rwx');
    a.writeByteArray(target);
    return true;
  }
  function worldGrassSet(on) {
    var ok = 0;
    for (var i = 0; i < WORLD_GRASS_PATCH.length; i++) {
      try { if (worldGrassBytes(WORLD_GRASS_PATCH[i], on)) ok++; }
      catch (e) { pushLine('world grass: 0x' + WORLD_GRASS_PATCH[i].va.toString(16) + ' ' + e); }
    }
    if (ok !== WORLD_GRASS_PATCH.length) {
      pushLine('world grass: only ' + ok + '/' + WORLD_GRASS_PATCH.length + ' sites applied');
      if (!ok) return false;
    }
    worldGrassOn = !!on;
    return true;
  }
  /* ---------- bow accuracy: give Shun's arrows an RNG cone (`bow accuracy ...`) ----------
     ZProjectileArrow::SetTarget(const float[3]) @0x6766a0 (RTTI vtable 0x7a38fc slot 36): ecx=arrow,
     stack arg = pointer to the target position. We rotate the aim direction by a random angle inside a
     cone before the engine reads it. The arrow's own position sits at this+0xC0 (the fn passes
     lea edx,[esi+0xC0] alongside the target), which gives us the true aim vector; if that read looks
     wrong we fall back to a plain random offset so the feature still works.
     Scope vs no-scope: ZNinjaPlayerActionFireSniperWeapon (player-only class, vtable 0x7916ac) slot 4
     runs while Shun is doing an AIMED shot, so seeing it recently => "scope". */
  var BOW_SETTARGET = 0x6766a0, BOW_SNIPER_ACT = 0x5e6fa0;
  var BOW_QUICK_ACT = 0x5b70f0, VT_ZFFPLAYER = 0x79038c;   // generic bow-fire action (shared with enemies)
  var BOW_FIRE = 0x676540;                                // arrow launch (thiscall, ret 0xc); pool stride 0x100
  var bowArrows = 1, bowInMulti = false, bowFireFn = null, bowSpeed = 1, bowUseNative = false;   // default: the manual cone (the one that worked); `bow native` opts into the engine's
  var bowSpread = { scope: 0, noscope: 0, enemy: 0, all: false };   // degrees; 0 = perfectly accurate (vanilla)
  // Reliable shooter test: SetProjectileInfo stores the activate struct's +0x00 (an OBJECT ID) into
  // arrow+0x34, and 0x4f8f60(id) resolves an id -> object*. So we can ask each arrow who fired it and
  // compare against the ZFFPlayer vtable — no guessing from which action class was running.
  var bowGetObj = null;
  function bowArrowIsPlayers(arrow) {
    try {
      if (!bowGetObj) return false;
      var id = arrow.add(0x34).readU32();
      if (!id) return false;
      var obj = bowGetObj(id);
      if (obj.isNull() || obj.compare(ptr(0x10000)) < 0) return false;
      return (obj.readU32() >>> 0) === (dcva(VT_ZFFPLAYER).toUInt32() >>> 0);
    } catch (e) { return false; }
  }
  var bowScopeSeen = 0, bowQuickSeen = 0, bowHooked = false, bowScratch = null, bowQuickHits = 0, bowQuickTotal = 0, bowDebug = 0, bowPlayerArrows = 0, bowEnemyArrows = 0, bowVolleys = 0;
  // Shun's QUICK shot uses the generic ZNinjaActorActionFireBow (same class enemy archers use), so we
  // decide ownership at runtime: walk the action object's first words looking for the player pointer
  // (gamedata+0xA2C) or a field pointing at an object whose vtable is ZFFPlayer.
  function bowActionIsPlayer(obj) {
    try {
      var gd = ptr(0x86382c).readPointer(); if (gd.isNull()) return false;
      var pl = gd.add(0xa2c).readPointer(); if (pl.isNull()) return false;
      var pvt = dcva(VT_ZFFPLAYER).toUInt32() >>> 0;
      for (var o = 0; o < 0x140; o += 4) {
        var v; try { v = obj.add(o).readPointer(); } catch (e) { continue; }
        if (v.equals(pl)) return true;
        try {
          if (!v.isNull() && v.compare(ptr(0x10000)) > 0 && v.compare(ptr(0x7fff0000)) < 0) {
            if ((v.readU32() >>> 0) === pvt) return true;     // field points straight at the player
          }
        } catch (e) {}
      }
    } catch (e) {}
    return false;
  }
  function bowInstall() {
    if (bowHooked) return true;
    try {
      bowScratch = Memory.alloc(16);
      bowGetObj = new NativeFunction(dcva(0x4f8f60), 'pointer', ['uint'], 'mscdecl');   // object id -> object*
      Interceptor.attach(dcva(BOW_SNIPER_ACT), { onEnter: function () { bowScopeSeen = Date.now(); } });
      // Multishot recon: walk UP the activation chain. 0x550120 = ZProjectileBase::SetProjectileInfo
      // (definitely runs — SetTarget is called from inside it). Its only static callers are 0x550cd9
      // (inside 0x550b7f) and the arrow override 0x6766e0 (which we proved is NOT used). 0x550b7f has no
      // static callers => the weapon dispatches it virtually, so log both levels' return addresses live.
      function bowRecon(tag) {
        return { onEnter: function (args) {
          if (bowDebug <= 0) return;
          try { var m = Process.findModuleByName('ninja.exe'), ra = this.returnAddress;
            log('bow: ' + tag + ' from ' + ra + '  static VA 0x' +
                (m ? ra.sub(m.base).add(ptr(0x400000)).toUInt32().toString(16) : '?') +
                '  this=' + this.context.ecx + '  arg0=' + args[0]);
          } catch (e) { log('bow recon err ' + e); } } };
      }
      Interceptor.attach(dcva(0x550120), bowRecon('SETPROJINFO'));   // base activation (real fn entry)
      // 0x550cd0 is the virtual override that calls the base (it sits in the arrow's SECOND vtable @0x781730 —
      // ZProjectileArrow has multiple inheritance, 2 RTTI locators). Its caller IS the fire routine.
      // Arrow ACTIVATE. Also where speed lives: activate+0x08 * 0.01 -> proj+0x74, and the movement step
      // is  distance = proj+0x74 * 100 * dt  (0x5510d0), i.e. constant-velocity, straight-line flight —
      // ZProjectileArrow has no gravity term (arcing projectiles are the separate ZProjectileBallistic).
      // The fire routine copies +0x74 into +0xB8 right AFTER this returns, so scaling here sticks.
      Interceptor.attach(dcva(0x550cd0), {
        onEnter: function (args) {
          this._p = this.context.ecx;
          // NATIVE SPREAD (what the enemy archers use): SetProjectileInfo feeds activate+0x20 (min) and
          // +0x24 (max) to 0x54f990, which rolls +/- rand*(max-min) on TWO perpendicular axes = a real
          // cone, correct at every range. This replaces my hand-rolled cone, whose fallback path used a
          // fixed-size jitter and so missed wildly at close range.
          if (bowUseNative) {
            try {
              var mineN = bowArrowIsPlayers(this.context.ecx);
              var scopedN = mineN && (Date.now() - bowScopeSeen) < 500;
              var vN = mineN ? (scopedN ? bowSpread.scope : bowSpread.noscope) : bowSpread.enemy;
              if (vN > 0) { args[0].add(0x20).writeFloat(0); args[0].add(0x24).writeFloat(vN); }
            } catch (e) {}
          }
          if (bowDebug <= 0) return;
          try { var m = Process.findModuleByName('ninja.exe'), ra = this.returnAddress;
            log('bow: ACTIVATE from ' + ra + '  static VA 0x' +
                (m ? ra.sub(m.base).add(ptr(0x400000)).toUInt32().toString(16) : '?') +
                '  this=' + this.context.ecx + '  arg0=' + args[0]);
          } catch (e) {} },
        onLeave: function () {
          if (bowSpeed === 1) return;
          try {
            var p = this._p;
            if (!(bowArrowIsPlayers(p) || bowSpread.all)) return;
            var s = p.add(0x74).readFloat();
            if (isFinite(s) && s > 0) p.add(0x74).writeFloat(s * bowSpeed);
          } catch (e) {}
        }
      });

      /* ---- MULTISHOT ----
         0x676540 = the arrow's launch routine (verified entry `sub esp,0x9c`, `ret 0xc` => thiscall,
         ecx = the arrow, 3 stack args). Live capture showed arrows come from a POOL with a fixed 0x100
         stride (…13f8, 14f8, 15f8 …), so to fire N we simply launch the NEXT pooled arrows with the same
         parameters. Each extra arrow still runs through SetTarget, so it gets its OWN random cone. */
      bowFireFn = new NativeFunction(dcva(BOW_FIRE), 'void', ['pointer', 'pointer', 'pointer', 'pointer'], 'thiscall');
      Interceptor.attach(dcva(BOW_FIRE), {
        onEnter: function (args) {
          this._n = 0;
          if (bowArrows <= 1 || bowInMulti) return;
          if (!(bowArrowIsPlayers(this.context.ecx) || bowSpread.all)) return;   // only multiply Shun's shots
          this._n = bowArrows; this._self = this.context.ecx;
          this._a = [args[0], args[1], args[2]];
        },
        onLeave: function () {
          if (!this._n) return;
          bowInMulti = true;                                   // our own calls re-enter this hook; don't recurse
          try {
            for (var k = 1; k < this._n; k++)
              bowFireFn(this._self.add(k * 0x100), this._a[0], this._a[1], this._a[2]);
            bowVolleys++;
          } catch (e) { log('bow multishot err ' + e); }
          bowInMulti = false;
        }
      });
      Interceptor.attach(dcva(BOW_QUICK_ACT), { onEnter: function () {
        bowQuickTotal++;
        if (bowActionIsPlayer(this.context.ecx)) { bowQuickSeen = Date.now(); bowQuickHits++; } } });
      Interceptor.attach(dcva(BOW_SETTARGET), { onEnter: function (args) {
        // Diagnostic for the multishot work: the caller of SetTarget IS the routine that fires an arrow.
        // Capturing it live (returnAddress on a direct hook is exact, unlike a stack walk on this FPO build)
        // tells us what to invoke N times for a volley.
        if (bowDebug > 0) { bowDebug--;
          try { var ra = this.returnAddress, m = Process.findModuleByName('ninja.exe');
            log('bow: SetTarget called from ' + ra + (m ? ('  static VA 0x' + ra.sub(m.base).add(ptr(0x400000)).toUInt32().toString(16)) : '') +
                '  arrow=' + this.context.ecx);
          } catch (e) { log('bow debug err ' + e); } }
        // Ask the ARROW who fired it (reliable), then pick the matching spread.
        var mine = bowArrowIsPlayers(this.context.ecx);
        var scoped = mine && (Date.now() - bowScopeSeen) < 500;
        var deg = mine ? (scoped ? bowSpread.scope : bowSpread.noscope) : bowSpread.enemy;
        if (mine) bowPlayerArrows++; else bowEnemyArrows++;
        if (bowUseNative) return;      // the engine already applied its own cone at activation
        if (deg <= 0) return;
        var p = args[0];
        var tx = p.readFloat(), ty = p.add(4).readFloat(), tz = p.add(8).readFloat();
        var ox = 0, oy = 0, oz = 0, haveOrigin = false;
        try { var s = this.context.ecx;
          ox = s.add(0xc0).readFloat(); oy = s.add(0xc4).readFloat(); oz = s.add(0xc8).readFloat();
          haveOrigin = isFinite(ox) && isFinite(oy) && isFinite(oz) && (Math.abs(ox) + Math.abs(oy) + Math.abs(oz)) > 0.001;
        } catch (e) { haveOrigin = false; }
        var a = deg * Math.PI / 180;
        var nx, ny, nz;
        if (haveOrigin) {
          var dx = tx - ox, dy = ty - oy, dz = tz - oz;
          var len = Math.sqrt(dx * dx + dy * dy + dz * dz);
          if (!(len > 1)) return;
          var ux = dx / len, uy = dy / len, uz = dz / len;
          // orthonormal basis perpendicular to the aim direction
          var hx = (Math.abs(uy) < 0.9) ? 0 : 1, hy = (Math.abs(uy) < 0.9) ? 1 : 0, hz = 0;
          var rx = uy * hz - uz * hy, ry = uz * hx - ux * hz, rz = ux * hy - uy * hx;
          var rl = Math.sqrt(rx * rx + ry * ry + rz * rz) || 1; rx /= rl; ry /= rl; rz /= rl;
          var qx = uy * rz - uz * ry, qy = uz * rx - ux * rz, qz = ux * ry - uy * rx;
          var th = Math.random() * 6.2831853, mag = Math.tan(a) * Math.sqrt(Math.random());
          var cth = Math.cos(th) * mag, sth = Math.sin(th) * mag;
          var vx = ux + rx * cth + qx * sth, vy = uy + ry * cth + qy * sth, vz = uz + rz * cth + qz * sth;
          var vl = Math.sqrt(vx * vx + vy * vy + vz * vz) || 1;
          nx = ox + vx / vl * len; ny = oy + vy / vl * len; nz = oz + vz / vl * len;
        } else {
          var r2 = Math.tan(a) * 100;   // fallback: absolute jitter (no usable origin)
          nx = tx + (Math.random() * 2 - 1) * r2; ny = ty + (Math.random() * 2 - 1) * r2; nz = tz + (Math.random() * 2 - 1) * r2;
        }
        bowScratch.writeFloat(nx); bowScratch.add(4).writeFloat(ny); bowScratch.add(8).writeFloat(nz);
        args[0] = bowScratch;
      }});
      bowHooked = true; return true;
    } catch (e) { log('bow hook install err ' + e); return false; }
  }

  // CHEAP "is C01 loaded?" check — just a couple of pointer reads, no memory scan. The player entity
  // (gamedata+0xA2C) only becomes valid once the level finishes loading.
  function tlLevelLoaded() {
    try { var gd = ptr(0x86382c).readPointer(); if (gd.isNull()) return false;
      var pl = gd.add(0xa2c).readPointer();
      return !pl.isNull() && pl.compare(ptr(0x10000)) > 0 && pl.compare(ptr(0x7fff0000)) < 0;
    } catch (e) { return false; }
  }
  // Background poll (Frida thread — the proven dyn_collision2 context). We poll ONLY the cheap check
  // above; the one heavy table scan happens inside spawnTestBox AFTER the level is loaded, so we never
  // scan memory during the load (that was wedging the loader). Extra settle delay after load, then spawn.
  function tlStartPoll() {
    if (tlPollTimer !== null) { clearInterval(tlPollTimer); tlPollTimer = null; }
    tlPollLeft = 80; var settle = 0;   // 80 * 500ms = 40s cap
    tlPollTimer = setInterval(function () {
      tlPollLeft--;
      if (tlLevelLoaded()) {
        if (++settle < 12) return;     // 12 CONSECUTIVE loaded reads (~6s) so the scene is fully stable (matches the standalone run's timing)
        clearInterval(tlPollTimer); tlPollTimer = null;
        try { spawnTestBox(); } catch (e) { log('test_level err ' + e); } return;
      }
      settle = 0;                      // not loaded (or flapped) -> restart the settle count
      if (tlPollLeft <= 0) { clearInterval(tlPollTimer); tlPollTimer = null; log('test_level: gave up waiting for C01'); }
    }, 500);
  }
  var lastLoaded = null;   // last level index we loaded via `load` (fallback for `restart`)
  /* ---------- FPS limiter (max_fps <n>, reset max_fps) — paces the real-frame EndScene pass ----------
     Uses QueryPerformanceCounter for a high-res frame clock; Sleep()s most of the wait (winmm
     timeBeginPeriod(1) for ~1ms granularity) then busy-waits the remainder to the exact target tick. */
  var K32 = Process.getModuleByName('kernel32.dll');
  var QPC = new NativeFunction(K32.getExportByName('QueryPerformanceCounter'), 'int', ['pointer']);
  var QPF = new NativeFunction(K32.getExportByName('QueryPerformanceFrequency'), 'int', ['pointer']);
  var SleepFn = new NativeFunction(K32.getExportByName('Sleep'), 'void', ['uint']);
  var _qbuf = Memory.alloc(8), _fbuf = Memory.alloc(8);
  QPF(_fbuf); var QPC_FREQ = _fbuf.readU64().toNumber();
  function qpcNow() { QPC(_qbuf); return _qbuf.readU64(); }
  var maxFps = 0, fpsNextTick = null, fpsTargetTicks = 0, timePeriodSet = false;

  // ── FPS / frametime overlay ────────────────────────────────────────────────
  // Drawn with the console's own ID3DXFont, so it works WITHOUT DXVK (DXVK_HUD only exists when
  // DXVK is installed, and native D3D9 measured better for this game — see the stutter notes).
  // Level 0 = off, 1 = fps only, 2 = + frametime, 3 = + min/max/1% low.
  var fpsOverlay = 0, ftLast = null, ftSamples = [], ftShown = { fps: 0, ms: 0, lo: 0, hi: 0, low1: 0 }, ftAccum = 0;
  function setFpsOverlay(n) { fpsOverlay = n | 0; ftSamples = []; ftLast = null; }
  function fpsSample() {
    var now = qpcNow();
    if (ftLast !== null) {
      var ms = now.sub(ftLast).toNumber() / QPC_FREQ * 1000;
      if (ms > 0 && ms < 2000) {
        ftSamples.push(ms);
        if (ftSamples.length > 240) ftSamples.shift();
        ftAccum += ms;
        // Refresh the displayed numbers ~4x/sec so they're readable instead of a blur.
        if (ftAccum >= 250 && ftSamples.length > 5) {
          ftAccum = 0;
          var s = ftSamples.slice().sort(function (a, b) { return a - b; });
          var sum = 0; for (var i = 0; i < s.length; i++) sum += s[i];
          var avg = sum / s.length;
          ftShown = { fps: 1000 / avg, ms: avg, lo: s[0], hi: s[s.length - 1],
                      low1: 1000 / s[Math.max(0, Math.floor(s.length * 0.99) - 1)] };
        }
      }
    }
    ftLast = now;
  }
  function fpsDraw() {
    if (fpsOverlay <= 0 || !ftShown.fps) return;
    var lh = (S.charH || 19) + 2, y = 8, C = 0xFF7CFC7C;
    text(ftShown.fps.toFixed(0) + ' fps', 10, y, C); y += lh;
    if (fpsOverlay >= 2) { text(ftShown.ms.toFixed(1) + ' ms', 10, y, C); y += lh; }
    if (fpsOverlay >= 3) {
      text('min ' + ftShown.lo.toFixed(1) + ' / max ' + ftShown.hi.toFixed(1) + ' ms', 10, y, C); y += lh;
      text('1% low ' + ftShown.low1.toFixed(0) + ' fps', 10, y, C);
    }
  }
  /* ---------- player position: bottom-right readout + offset finder ----------
     The offset of the player's world position inside ZFFPlayer isn't known yet, so `scan` finds it
     empirically: snapshot the object, walk, snapshot again, and keep the offsets whose three
     consecutive floats all moved by a believable amount. Same method that pinned down the stamina
     and health fields. Once locked it's remembered in the save file. */
  var posOverlay = 0, POS_OFF = null, posSnap = null;
  var POS_SCAN_LO = 0x10, POS_SCAN_HI = 0x1200;      // ZGEOM base members live low in the object

  function posRead() {
    if (POS_OFF === null) return null;
    var pl = (typeof posBase === 'function') ? posBase() : ninjaPlayer(); if (!pl) return null;
    try {
      var x = pl.add(POS_OFF).readFloat(),
          y = pl.add(POS_OFF + 4).readFloat(),
          z = pl.add(POS_OFF + 8).readFloat();
      if (!isFinite(x) || !isFinite(y) || !isFinite(z)) return null;
      return { x: x, y: y, z: z };
    } catch (e) { return null; }
  }
  function posDraw() {
    if (posOverlay <= 0) return;
    var lh = (S.charH || 19) + 2, C = 0xFF7CFC7C;
    var lines;
    if (POS_OFF === null) {
      lines = ['position: offset not found yet', 'run `player position scan`, walk, scan again'];
      C = 0xFFD9B27C;
    } else {
      var p = posRead();
      lines = p ? ['x ' + p.x.toFixed(1) + '   y ' + p.y.toFixed(1) + '   z ' + p.z.toFixed(1)]
                : ['position: no player (menu / loading)'];
      if (!p) C = 0xFF9A9A9E;
    }
    // bottom-right, clear of the console panel which occupies the lower-left 40%
    var y0 = S.sh - 12 - lh * lines.length;
    for (var i = 0; i < lines.length; i++) {
      var w = lines[i].length * (S.charW || 9);
      text(lines[i], S.sh ? (S.sw - 14 - w) : 10, y0 + i * lh, C);
    }
  }
  function posSnapshot() {
    var pl = ninjaPlayer(); if (!pl) return null;
    var out = {};
    try {
      for (var o = POS_SCAN_LO; o <= POS_SCAN_HI; o += 4) {
        var v = pl.add(o).readFloat();
        if (isFinite(v) && Math.abs(v) > 1e-4 && Math.abs(v) < 1e6) out[o] = v;
      }
    } catch (e) {}
    return out;
  }
  function posScan() {
    var pl = ninjaPlayer();
    if (!pl) { pushLine('no player — load a level first'); return; }
    var now = posSnapshot();
    if (!now) { pushLine('could not read the player object'); return; }
    if (!posSnap) {
      posSnap = now;
      pushLine('snapshot taken at your current spot.');
      pushLine('now WALK a good distance (not just turn), then run `player position scan` again.');
      return;
    }
    // a position vector = three consecutive floats that ALL moved, by metres not miles
    var cands = [];
    for (var o in now) {
      o = o | 0;
      var a = posSnap[o], b = posSnap[o + 4], c = posSnap[o + 8];
      if (a === undefined || b === undefined || c === undefined) continue;
      if (now[o + 4] === undefined || now[o + 8] === undefined) continue;
      var d0 = Math.abs(now[o] - a), d1 = Math.abs(now[o + 4] - b), d2 = Math.abs(now[o + 8] - c);
      var moved = [d0, d1, d2].filter(function (d) { return d > 0.05; }).length;
      var big   = [d0, d1, d2].filter(function (d) { return d > 5000; }).length;
      if (moved >= 2 && big === 0) cands.push({ off: o, d: d0 + d1 + d2, v: [now[o], now[o + 4], now[o + 8]] });
    }
    posSnap = null;
    if (!cands.length) { pushLine('nothing moved coherently — walk further and try again'); return; }
    cands.sort(function (p, q) { return q.d - p.d; });
    pushLine(cands.length + ' candidate(s):');
    for (var i = 0; i < Math.min(6, cands.length); i++) {
      var c2 = cands[i];
      pushLine('  +0x' + c2.off.toString(16) + '   ' + c2.v.map(function (n) { return n.toFixed(1); }).join(', ')
               + '   moved ' + c2.d.toFixed(1));
    }
    POS_OFF = cands[0].off;
    send({ type: 'dc_save', key: 'player_pos_off', value: POS_OFF });
    pushLine('locked to +0x' + POS_OFF.toString(16) + ' — `player position on` to watch it.');
    pushLine('if it looks wrong, pick another with `player position off 0x<offset>`');
  }

  /* ---------- teleport ----------
     Writing the three floats is the whole trick, but it's also the proof the offset is right: if the
     player moves, +0x458 IS the position. Waypoints are saved so they survive a restart. */
  var posMarks = {};
  function posWrite(x, y, z) {
    if (POS_OFF === null) { pushLine('no offset yet — run `player position scan`'); return false; }
    var pl = posBase();
    if (!pl) { pushLine('no player loaded'); return false; }
    try {
      pl.add(POS_OFF).writeFloat(x);
      pl.add(POS_OFF + 4).writeFloat(y);
      pl.add(POS_OFF + 8).writeFloat(z);
      return true;
    } catch (e) { pushLine('write failed: ' + e); return false; }
  }
  function posMarksSave() { send({ type: 'dc_save', key: 'player_marks', value: posMarks }); }

  /* +0x458 turned out to be an OUTPUT: the engine recomputes it every frame, so writing it never
     moves anybody. The authoritative copy must hold the same numbers, so look for them — first
     inside the player object, then one level down through its pointer fields (a physics/controller
     object is the usual owner). */
  function posFindSource() {
    var pl = ninjaPlayer();
    if (!pl) { pushLine('no player loaded'); return; }
    var cur = posRead();
    if (!cur) { pushLine('no position to match'); return; }
    var d = function (t) { pushLine(t); log('POSSRC ' + t); };
    d('looking for ' + cur.x.toFixed(1) + ', ' + cur.y.toFixed(1) + ', ' + cur.z.toFixed(1));
    var EPS = 1.0, hitsSelf = [], ptrs = [];
    function triple(base, o) {
      try {
        var a = base.add(o).readFloat(), b = base.add(o + 4).readFloat(), c = base.add(o + 8).readFloat();
        return (Math.abs(a - cur.x) < EPS && Math.abs(b - cur.y) < EPS && Math.abs(c - cur.z) < EPS);
      } catch (e) { return false; }
    }
    for (var o = 0x10; o <= 0x11000; o += 4) {
      if (o !== POS_OFF && triple(pl, o)) hitsSelf.push(o);
      try {                                                   // collect plausible heap pointers
        var v = pl.add(o).readU32() >>> 0;
        if (v > 0x10000 && v < 0x7ff00000 && (v & 3) === 0) ptrs.push({ off: o, p: ptr(v) });
      } catch (e) {}
    }
    d('in the player object: ' + (hitsSelf.length
      ? hitsSelf.map(function (x) { return '+0x' + x.toString(16); }).join(' ') : 'none'));

    var found = 0;
    for (var i = 0; i < ptrs.length && found < 12; i++) {
      for (var o2 = 0; o2 <= 0x600; o2 += 4) {
        if (triple(ptrs[i].p, o2)) {
          d('  via ptr at +0x' + ptrs[i].off.toString(16) + ' -> ' + ptrs[i].p + ' +0x' + o2.toString(16));
          found++; break;
        }
      }
    }
    if (!found) d('  nothing matched through the pointer fields (' + ptrs.length + ' scanned)');
    d('try one with: player position usesrc <ptrOffset> <fieldOffset>   (or `player position off 0x..` for a self hit)');
  }
  // Point the read/write at a field inside an object the player points to, instead of the player.
  var POS_VIA = null;
  function posBase() {
    var pl = ninjaPlayer(); if (!pl) return null;
    if (POS_VIA === null) return pl;
    try { var q = pl.add(POS_VIA).readPointer(); return q.isNull() ? null : q; } catch (e) { return null; }
  }

  /* A single write loses: the engine rewrites this field every tick, so 250ms later the old value is
     back. Instead hold the target for a run of frames from the EndScene hook — the engine's own
     update then reads OUR value as the current position rather than overwriting it once. */
  /* Catch the engine teleporting the player (a cutscene, a quest gate) and report every field that
     changed in that same frame. The authoritative position MUST move when the game moves you, so
     this uses the game's own teleport as ground truth instead of guessing at offsets. */
  var posWatch = 0, posWatchPrev = null, posWatchBuf = null, POS_OBJ_LEN = 0x11000;
  function posWatchTick() {
    if (!posWatch || POS_OFF === null) return;
    var pl = ninjaPlayer(); if (!pl) { posWatchPrev = null; return; }
    var cur;
    try { cur = pl.readByteArray(POS_OBJ_LEN); } catch (e) { return; }
    var here = posRead();
    if (posWatchPrev && here && posWatchLast) {
      var d = Math.abs(here.x - posWatchLast.x) + Math.abs(here.y - posWatchLast.y) + Math.abs(here.z - posWatchLast.z);
      if (d > posWatchMin) {                                     // a jump, not walking
        var a = new Float32Array(posWatchPrev), b = new Float32Array(cur), changed = [];
        for (var i = 4; i < a.length && changed.length < 40; i++) {
          var va = a[i], vb = b[i];
          if (!isFinite(va) || !isFinite(vb)) continue;
          if (Math.abs(vb - va) > 50) changed.push({ off: i * 4, from: va, to: vb });
        }
        log('POSJUMP moved ' + d.toFixed(0) + ' units in one frame — ' + changed.length + ' field(s) changed with it');
        for (var k = 0; k < changed.length; k++) {
          var c = changed[k];
          log('POSJUMP   +0x' + c.off.toString(16) + '  ' + c.from.toFixed(1) + ' -> ' + c.to.toFixed(1));
        }
        pushLine('teleport captured — ' + changed.length + ' fields logged');
        posWatch = 0;                                            // one capture is enough
      }
    }
    posWatchPrev = cur; posWatchLast = here;
  }
  var posWatchLast = null, posWatchMin = 300;

  /* THE right way to move the player: ZGEOM::SetPos, vtable slot 36.
     Slot numbering comes from ReHitman's reversed ZGEOM (verified against its own `CalcCenSize //#17`
     marker), and retail confirms it — slot 36 on both ZGEOM (0x774894) and ZFFPlayer (0x79038c) is
     the same thunk `mov ecx,[ecx+4]; jmp 0x4311d0`, i.e. delegate to m_baseGeom at +0x4 exactly as
     ReHitman documents. Writing the position field could never work because the engine recomputes
     it; this asks the engine to move us instead.
     Called from the EndScene hook so it runs on the game's own thread — calling engine code from a
     Frida timer thread is how you get random crashes. */
  // ReHitman's ZGEOM vtable, all confirmed present in retail:
  //   35 SetMat   36 SetPos   37 SetMatPos   38 SetWorldPosition   39 SetRootTM
  // 36 moves the geometry but the camera doesn't follow, so 38 is the one to try next.
  var ZGEOM_SETPOS_SLOT = 38, posSetPosFn = null, posPending = null;
  // Arity per ReHitman's declarations — calling a 2-arg method with 1 argument reads garbage as its
  // second parameter, which is exactly why slot 37 did nothing:
  //   35 SetMat(mat)  36 SetPos(vec)  37 SetMatPos(mat,vec)  38 SetWorldPosition(vec)  39 SetRootTM(mat,vec)
  var POS_SLOT_ARGS = { 35: 'm', 36: 'v', 37: 'mv', 38: 'v', 39: 'mv' };
  function posSetPos(pl, x, y, z) {
    try {
      var kind = POS_SLOT_ARGS[ZGEOM_SETPOS_SLOT] || 'v';
      var vt = pl.readPointer();
      var fn = vt.add(ZGEOM_SETPOS_SLOT * PS).readPointer();
      var vec = Memory.alloc(12);
      vec.writeFloat(x); vec.add(4).writeFloat(y); vec.add(8).writeFloat(z);
      var mat = Memory.alloc(36);                       // 3x3 identity — keeps the call well-formed
      for (var i = 0; i < 9; i++) mat.add(i * 4).writeFloat((i % 4 === 0) ? 1.0 : 0.0);
      if (kind === 'v') {
        new NativeFunction(fn, 'void', ['pointer', 'pointer'], 'thiscall')(pl, vec);
      } else if (kind === 'm') {
        new NativeFunction(fn, 'void', ['pointer', 'pointer'], 'thiscall')(pl, mat);
      } else {
        new NativeFunction(fn, 'void', ['pointer', 'pointer', 'pointer'], 'thiscall')(pl, mat, vec);
      }
      return true;
    } catch (e) { log('POSTP slot ' + ZGEOM_SETPOS_SLOT + ' threw: ' + e); return false; }
  }
  function posPendingTick() {
    if (posVerify) {                       // read the cache a few frames later, once the engine
      if (--posVerify.n <= 0) {            // has had a chance to refresh it
        var pl2 = ninjaPlayer();
        var now = null;
        if (pl2) { try { now = { x: pl2.add(0x458).readFloat(), y: pl2.add(0x45c).readFloat(),
                                 z: pl2.add(0x460).readFloat() }; } catch (e) {} }
        var m = 'slot ' + posVerify.slot + ' -> ' +
          (now ? now.x.toFixed(0) + ',' + now.y.toFixed(0) + ',' + now.z.toFixed(0) : '?') +
          '   (asked for ' + posVerify.want.map(function (v) { return v.toFixed(0); }).join(',') + ')';
        var hit = now && Math.abs(now.x - posVerify.want[0]) < 50 && Math.abs(now.z - posVerify.want[2]) < 50;
        m += hit ? '   MOVED' : '   no change';
        pushLine(m); log('POSTP ' + m);
        posVerify = null;
      }
      return;
    }
    if (!posPending) return;
    var pl = ninjaPlayer();
    if (!pl) { posPending = null; return; }
    var t = posPending; posPending = null;
    var ok = posSetPos(pl, t.x, t.y, t.z);
    log('POSTP called slot ' + ZGEOM_SETPOS_SLOT + ' ' + (ok ? 'ok' : 'FAILED'));
    posVerify = { n: 8, want: [t.x, t.y, t.z], slot: ZGEOM_SETPOS_SLOT };
  }
  var posVerify = null;

  var posForce = null;
  function posForceSet(x, y, z, frames) { posForce = { x: x, y: y, z: z, n: frames || 20 }; }
  function posForceTick() {
    if (!posForce) return;
    if (posForce.n-- <= 0) { posForce = null; return; }
    if (POS_OFF === null) { posForce = null; return; }
    var pl = posBase(); if (!pl) return;
    try {
      pl.add(POS_OFF).writeFloat(posForce.x);
      pl.add(POS_OFF + 4).writeFloat(posForce.y);
      pl.add(POS_OFF + 8).writeFloat(posForce.z);
    } catch (e) { posForce = null; }
  }

  function setMaxFps(n) {
    n = n | 0;
    if (n <= 0) { maxFps = 0; fpsNextTick = null; return; }
    if (n < 5) n = 5; if (n > 1000) n = 1000;
    maxFps = n; fpsTargetTicks = QPC_FREQ / n; fpsNextTick = null;
    if (!timePeriodSet) { try { var wm = Process.findModuleByName('winmm.dll') || Module.load('winmm.dll'); new NativeFunction(wm.getExportByName('timeBeginPeriod'), 'uint', ['uint'])(1); timePeriodSet = true; } catch (e) {} }
  }
  function fpsPace() {
    if (maxFps <= 0) return;
    var now = qpcNow();
    if (fpsNextTick === null) { fpsNextTick = now.add(Math.round(fpsTargetTicks)); return; }
    if (fpsNextTick.compare(now) > 0) {
      var rem = fpsNextTick.sub(now).toNumber();
      var ms = Math.floor(rem / QPC_FREQ * 1000) - 1;
      if (ms > 0) SleepFn(ms);
      var g = 0; while (qpcNow().compare(fpsNextTick) < 0 && ++g < 20000000) {}
    }
    fpsNextTick = fpsNextTick.add(Math.round(fpsTargetTicks));
    var n2 = qpcNow();
    if (fpsNextTick.compare(n2) < 0) fpsNextTick = n2;   // fell behind -> resync so it never runs away
  }
  /* ---------- timescale (timescale <n>%, reset timescale) — CE-style clock speedhack ----------
     Interceptor.attach onLeave on QueryPerformanceCounter (+timeGetTime): the real fn runs, we only
     rescale its output (fake = fakeBase + (real-realBase)*factor). Rebases on change (no time jump). */
  var tsFactor = 1.0, setTimescale = null;   // timescale infrastructure kept dormant (command removed for now)
  (function () {
    try {
      var qAddr = K32.getExportByName('QueryPerformanceCounter');
      var origQpc = new NativeFunction(qAddr, 'int', ['pointer']);
      var _tb = Memory.alloc(8); origQpc(_tb);
      var qReal = _tb.readU64(), qFake = _tb.readU64(), qLast = _tb.readU64();
      Interceptor.attach(qAddr, {
        onEnter: function (a) { this.out = a[0]; },
        onLeave: function (r) { if (r.toInt32() === 0) return;
          try { var real = this.out.readU64(); qLast = real;
            this.out.writeU64(qFake.add(Math.round(real.sub(qReal).toNumber() * tsFactor))); } catch (e) {} }
      });
      var wm = Process.findModuleByName('winmm.dll') || Module.load('winmm.dll');
      var tAddr = wm.getExportByName('timeGetTime');
      var origTgt = new NativeFunction(tAddr, 'uint32', []);
      var tReal = origTgt(), tFake = tReal, tLast = tReal;
      Interceptor.attach(tAddr, { onLeave: function (r) {
        try { var real = r.toUInt32() >>> 0; tLast = real;
          r.replace(ptr((tFake + Math.round(((real - tReal) >>> 0) * tsFactor)) >>> 0)); } catch (e) {} }});
      setTimescale = function (f) {
        qFake = qFake.add(Math.round(qLast.sub(qReal).toNumber() * tsFactor)); qReal = qLast;
        tFake = (tFake + Math.round(((tLast - tReal) >>> 0) * tsFactor)) >>> 0; tReal = tLast;
        tsFactor = f;
      };
    } catch (e) { log('timescale init err ' + e); }
  })();
  /* ---------- inventory access: player=[[ninja+0x46382C]+0xA2C], inv=player+0x10F8C (ZFF2Inventory)
     inv+0x30 = stack count; inv+0x34+i*4 = ZNinjaInventoryStack*; stack: +0 count, +4 max, +8 itemType. */
  // type -> friendly name, from the eFF2ItemType enum in ninja.pdb (all 91 items, exact values).
  var ITEM_NAMES = { 1:'cherrybomb', 2:'smokebomb', 3:'pepperbomb', 4:'caltrops', 5:'shuriken', 6:'katana', 7:'katana2', 8:'sword', 9:'bow', 10:'firebow', 11:'gruntspear', 12:'spear', 13:'hammer', 14:'fireball', 15:'fishingrod', 16:'club', 17:'tengustaff', 18:'hat', 19:'hatpaddle', 20:'sheath', 21:'raspberry', 22:'captainkatana', 23:'clubbyhand', 24:'bosssword', 25:'bossspear', 26:'blowpipe', 27:'monkpipe', 28:'sushi', 29:'timebomb', 30:'assassinsword', 31:'scroll_detectshrine', 32:'scroll_possess', 33:'scroll_fireball', 34:'scroll_tornado', 35:'scroll_camouflage', 36:'scroll_lightning', 37:'scroll_sunrays', 38:'scroll_sonicboom', 39:'scroll_walloforce', 40:'scroll_icestorm', 41:'scroll_slowtime', 42:'scroll_meteor', 43:'apple', 44:'cherry', 45:'peach', 46:'pear', 47:'burdockflower', 48:'anemone', 49:'bluepetal', 50:'tigerlily', 51:'oystermushroom', 52:'mountainfire', 53:'spearofashida', 54:'stonecap', 55:'ginsengroot', 56:'horsetails', 57:'wildparsley', 58:'sacredlotus', 59:'healingpotion', 60:'samuraihealingbrew', 61:'flaskofstrongginseng', 62:'waterwalk', 63:'flaskofunstableenergy', 64:'honeycomb', 65:'alchemykit', 66:'arrows', 67:'burpingpotion', 68:'flaskofarrowshield', 69:'flaskofstrangebrew', 70:'essenceofthefish', 71:'sniperbow', 72:'claw', 73:'coins', 74:'recipe_majorhealing', 75:'recipe_samuraihealing', 76:'recipe_ginger', 77:'recipe_waterwalk', 78:'recipe_barkskin', 79:'recipe_burp', 80:'recipe_shield', 81:'recipe_strangebrew', 82:'recipe_fish', 83:'recipe_fireoil', 84:'firearrow', 85:'fireballshrapnel', 86:'icicle', 87:'meteoremitter', 88:'tengufishingrod', 89:'rocketbow', 90:'jizo', 91:'flamingoilpotion' };
  function itemLabel(ty) { return ITEM_NAMES[ty] ? ITEM_NAMES[ty] : ('type' + ty); }
  // Only real collectable pouch items are settable BY NAME / shown in autocomplete. The rest of the enum
  // (Hiro's melee weapon, enemy/boss weapons, projectiles, spell emitters) does nothing when "set", so it's
  // excluded here — still reachable via "set type<#>" for experimenting. ITEM_NAMES stays full for labels.
  var USABLE_TYPES = [1,2,3,4,5,28,29,47,48,49,50,51,52,53,54,55,56,57,58,59,60,61,63,64,67,68,69,70,73,91];  // inventory items only + coins: throwables, food (sushi/honey), plants, potions. Fruit = instant-heal pickups, not stored.
  var NAME_TO_TYPE = (function () { var m = {}; for (var i = 0; i < USABLE_TYPES.length; i++) { var t = USABLE_TYPES[i]; if (ITEM_NAMES[t]) m[ITEM_NAMES[t]] = t; } return m; })();
  var ITEM_NAME_LIST = Object.keys(NAME_TO_TYPE).sort();
  // resolve a user token -> item type: friendly name, alias, or type<#>. Returns null if unknown.
  function resolveItemType(tgt) {
    if (NAME_TO_TYPE.hasOwnProperty(tgt)) return NAME_TO_TYPE[tgt];
    if (tgt === 'shuriken' || tgt === 'shurikens') return 5;                              // singular alias
    if (tgt.indexOf('type') === 0 && isFinite(parseInt(tgt.slice(4), 10))) return parseInt(tgt.slice(4), 10);
    return null;
  }
  function realPtr(p) { return !p.isNull() && p.compare(ptr('0x1000000')) > 0 && p.compare(ptr('0x7ff00000')) < 0; }
  function invFrom(gdAddr) {                       // resolve inventory from a game-data global, fully validated
    try {
      var gd = dcva(gdAddr).readPointer(); if (!realPtr(gd)) return null;
      var pl = gd.add(0xa2c).readPointer(); if (!realPtr(pl)) return null;           // player (invalid in menus)
      var inv = pl.add(0x10f8c).readPointer(); if (!realPtr(inv)) return null;
      var n = inv.add(0x30).readU32(); if (n < 1 || n > 400) return null;            // plausible stack count
      if (!realPtr(inv.add(0x34).readPointer())) return null;                        // first stack must be a real ptr
      return inv;
    } catch (e) { return null; }
  }
  // ZFFGameData global = ninja+0x86382C (the reliable one); +0x46382C tried as fallback.
  function getInv() { return invFrom(0x86382c) || invFrom(0x46382c); }
  // Same chain but also returns the player, needed to re-equip an item that ran out (un-stick from 0).
  function invPlayerFrom(gdAddr) {
    try {
      var gd = dcva(gdAddr).readPointer(); if (!realPtr(gd)) return null;
      var pl = gd.add(0xa2c).readPointer(); if (!realPtr(pl)) return null;
      var inv = pl.add(0x10f8c).readPointer(); if (!realPtr(inv)) return null;
      var n = inv.add(0x30).readU32(); if (n < 1 || n > 400) return null;
      if (!realPtr(inv.add(0x34).readPointer())) return null;
      return { inv: inv, player: pl };
    } catch (e) { return null; }
  }
  function getInvPlayer() { return invPlayerFrom(0x86382c) || invPlayerFrom(0x46382c); }
  // The chain (gamedata+0xA2C) sometimes resolves a STALE/ghost player after save reloads. The consume
  // function 0x60a0c0 is always called on the REAL active stack, whose +0x1c is the REAL player. Capture it
  // on every item use; prefer it over the chain. (Verified: chain gave a ghost stack while the hook gave the
  // real one you actually throw from.)
  var capPlayer = null;
  (function hookConsumeCapture() {
    try {
      Interceptor.attach(dcva(0x60a0c0), { onEnter: function () {
        try { var st = this.context.ecx; var o = st.add(0x1c).readPointer(); if (realPtr(o)) capPlayer = o; } catch (e) {}
      } });
    } catch (e) {}
  })();

  /* ---------- stamina: scale run/Shadow-Ki drain + recovery (ZFFPlayer::m_fShadowKi @ +0x109D0) ----------
     Two separate meters live on ZFFPlayer (proto PDB): m_fKi @+0x109C8 = the Kuji magic energy
     (orb-refilled), m_fShadowKi @+0x109D0 = the run stamina. m_fShadowKi is a "shadow-ki USED"
     accumulator (cf. m_fShadowKiUsedThisFrame): it RISES while sprinting (drain) via
     UseShadowKiForSprinting/Roll/Swim and FALLS while resting (recovery) — verified in-game.
     No native hook needed — a tick watches the field and re-scales each per-frame delta:
       `stamina drain   <%>`  scales the RISE   (0 = never drains / infinite sprint, 200 = twice as fast)
       `stamina recover <%>`  scales the FALL   (0 = never recovers, 200 = recovers twice as fast)
     100% = default for either. */
  var SHADOWKI_OFF = 0x109d0, SHADOWKI_USETIME_OFF = 0x109d8;   // m_fShadowKi, m_fShadowKiUseTime (recovery gate)
  var staminaDrain = null, staminaRecover = null, staminaDelay = null;    // drain/recover = fractions; delay = seconds (null = game default)
  var staminaPrev = null, staminaLastDrainMs = 0, staminaTimer = null;
  function ninjaPlayer() {
    try {
      var gd = dcva(0x86382c).readPointer(); if (!realPtr(gd)) return null;
      var pl = gd.add(0xa2c).readPointer(); if (!realPtr(pl)) return null;
      if ((pl.readU32() >>> 0) !== (dcva(VT_ZFFPLAYER).toUInt32() >>> 0)) return null;   // must be a ZFFPlayer
      return pl;
    } catch (e) { return null; }
  }
  function staminaActive() { return staminaDrain !== null || staminaRecover !== null || staminaDelay !== null; }
  function staminaTick() {
    if (!staminaActive()) return;
    var pl = ninjaPlayer(); if (!pl) { staminaPrev = null; return; }        // menus / loading → wait
    try {
      var f = pl.add(SHADOWKI_OFF), cur = f.readFloat();
      if (staminaPrev === null) { staminaPrev = cur; staminaLastDrainMs = Date.now(); return; }
      var d = cur - staminaPrev;

      if (d > 1e-6) {                                                      // rising = draining (sprint in progress)
        staminaLastDrainMs = Date.now();
        if (staminaDrain !== null) { var s = staminaPrev + d * staminaDrain; if (s < 0) s = 0; f.writeFloat(s); staminaPrev = s; }
        else staminaPrev = cur;
        return;
      }

      // not draining → enforce a custom recovery delay (hold the meter, then release the game's gate)
      if (staminaDelay !== null && cur > 0) {
        var elapsed = (Date.now() - staminaLastDrainMs) / 1000;
        if (elapsed < staminaDelay) {                                      // inside our window → freeze the meter (no recovery yet)
          if (cur < staminaPrev - 1e-6) f.writeFloat(staminaPrev);        // undo any early recovery the game started
          return;                                                         // keep staminaPrev (held)
        }
        try { pl.add(SHADOWKI_USETIME_OFF).writeFloat(0); } catch (e) {}  // window elapsed → clear the recovery gate so it recovers now
      }

      if (d < -1e-6 && staminaRecover !== null) {                         // falling = recovering (rest) → scale
        var s2 = staminaPrev + d * staminaRecover; if (s2 < 0) s2 = 0; f.writeFloat(s2); staminaPrev = s2;
      } else { staminaPrev = cur; }                                       // untouched direction — follow the game
    } catch (e) { staminaPrev = null; }
  }
  function staminaEnsureTimer() {
    if (staminaActive() && !staminaTimer) staminaTimer = setInterval(staminaTick, 8);
    if (!staminaActive() && staminaTimer) { clearInterval(staminaTimer); staminaTimer = null; }
    staminaPrev = null;
  }
  function staminaSetDrain(pct)   { staminaDrain   = (pct === null || Math.abs(pct - 1) < 1e-6) ? null : pct; staminaEnsureTimer(); }
  function staminaSetRecover(pct) { staminaRecover = (pct === null || Math.abs(pct - 1) < 1e-6) ? null : pct; staminaEnsureTimer(); }
  function staminaSetDelay(sec)   { staminaDelay   = (sec === null) ? null : sec; staminaEnsureTimer(); }
  function showStamina() {
    pushLine('stamina drain   = ' + (staminaDrain   === null ? '100% (default)' : Math.round(staminaDrain   * 100) + '%'));
    pushLine('stamina recover = ' + (staminaRecover === null ? '100% (default)' : Math.round(staminaRecover * 100) + '%'));
    pushLine('stamina delay = ' + (staminaDelay === null ? 'game default' : staminaDelay + 's'));
  }

  /* ---------- damagetakenmultiplier: scale the damage the PLAYER takes ----------
     This IS the knob the difficulty tiers use: <tier>.player.fReceivingDamageMultiplier
     (easy 0.6 / medium 1.0 / hard 1.5 — confirmed from ninja.exe). We apply it live as a custom %:
     watch the player's current HP and re-scale only its DROPS. (fDealingDamageMultiplier — damage you
     DEAL — has no per-tier value, so difficulty does NOT change your damage output; that's why this is
     "damage taken", not "damage given".)
     Player HP = ZFFPlayer+0x10D70 -> ZHitpoints{ m_fHitpoints@+4, m_fMaxHitpoints@+8, m_bIsPlayer@+0x20 }.
       100 = normal   ·   60 = easy   ·   150 = hard   ·   0 = invincible   ·   200 = double. */
  var PLAYER_HP_PTR = 0x10d70;
  var dmgTakenPct = null, hpPrev = null, dtmTimer = null;
  function playerHP() {                                                 // the player's ZHitpoints, validated
    var pl = ninjaPlayer(); if (!pl) return null;
    try {
      var hp = pl.add(PLAYER_HP_PTR).readPointer(); if (!realPtr(hp)) return null;
      if (hp.add(0x20).readU8() !== 1) return null;                    // m_bIsPlayer must be set
      var mx = hp.add(8).readFloat(); if (!(mx > 0 && mx < 100000)) return null;
      return hp;
    } catch (e) { return null; }
  }
  function dtmTick() {
    if (dmgTakenPct === null) return;
    var hp = playerHP(); if (!hp) { hpPrev = null; return; }
    try {
      var f = hp.add(4), cur = f.readFloat();
      if (hpPrev === null) { hpPrev = cur; return; }
      if (cur < hpPrev - 1e-4) {                                        // took damage this tick
        var scaled = hpPrev - (hpPrev - cur) * dmgTakenPct;
        if (scaled < 0) scaled = 0;
        var mx = hp.add(8).readFloat(); if (scaled > mx) scaled = mx;
        f.writeFloat(scaled); hpPrev = scaled;
      } else { hpPrev = cur; }                                         // healed / idle — follow the game
    } catch (e) { hpPrev = null; }
  }
  function dtmSet(pct) {
    dmgTakenPct = (pct === null || Math.abs(pct - 1) < 1e-6) ? null : pct; hpPrev = null;
    if (dmgTakenPct !== null && !dtmTimer) dtmTimer = setInterval(dtmTick, 8);
    if (dmgTakenPct === null && dtmTimer) { clearInterval(dtmTimer); dtmTimer = null; }
  }
  function showDtm() {
    pushLine('damage taken multiplier = ' + (dmgTakenPct === null ? '100% (normal)' : Math.round(dmgTakenPct * 100) + '%' + (dmgTakenPct === 0 ? ' (invincible)' : '')));
  }

  /* ---------- maxhealth / heal: two SEPARATE knobs on ZHitpoints (default max 150, see stats_reference.md)
     Re-uses playerHP()/PLAYER_HP_PTR above. Deliberately NOT tied together:
       maxhealth <n>  only touches the ceiling (+8) -- watched continuously (like stamina/dtm) because the
                      level re-inits it from the 150.0 config default on load/respawn. Only clamps current
                      DOWN if it would now exceed the new max (an invalid state); never bumps current up --
                      raising your max doesn't hand you a free heal.
       heal <n>       a one-shot set of current HP (+4) only, clamped to whatever max currently is. Not
                      watched -- it's an action (like a potion), not a standing override.
     Both session-only (not persisted to globalUserSaveFile) -- same category as stamina/dtm/bow. */
  var healthMaxOverride = null, healthTimer = null, hardcoreMode = false;
  function healthTick() {
    if (healthMaxOverride === null) return;
    var hp = playerHP(); if (!hp) return;
    try {
      var mx = hp.add(8).readFloat();
      if (Math.abs(mx - healthMaxOverride) > 1e-3) hp.add(8).writeFloat(healthMaxOverride);
      // Checked EVERY tick, independent of whether max just drifted -- confirmed live (spawn_hp_watch.py)
      // that the game's own heal action sets m_fHitpoints to an absolute value with NO regard for
      // m_fMaxHitpoints at all (cur jumped to 151, then 201, while max sat unchanged at our override of 1).
      // The old code only ever re-checked cur inside the "max drifted" branch, so once max settled at our
      // override it stopped watching cur entirely -- that's why healing kept sticking above the cap.
      var cur = hp.add(4).readFloat();
      if (cur > healthMaxOverride) hp.add(4).writeFloat(healthMaxOverride);   // clamp down only -- never top up
    } catch (e) {}
  }
  function healthSetMax(n) {
    healthMaxOverride = n;
    if (n !== null) {
      if (!healthTimer) healthTimer = setInterval(healthTick, 250);
      var hp = playerHP();
      if (hp) { try {
        hp.add(8).writeFloat(n);
        if (hp.add(4).readFloat() > n) hp.add(4).writeFloat(n);   // clamp current down only
      } catch (e) {} }
    } else if (healthTimer) { clearInterval(healthTimer); healthTimer = null; }
  }
  function healSet(n) {                     // one-shot current-HP set, clamped to current max
    var hp = playerHP(); if (!hp) return null;
    try {
      var mx = hp.add(8).readFloat();
      var v = Math.max(0, Math.min(mx, n));
      hp.add(4).writeFloat(v);
      return { cur: v, max: mx };
    } catch (e) { return null; }
  }
  function showHealth() {
    var hp = playerHP();
    if (!hp) { pushLine('health: no player loaded (' + (healthMaxOverride === null ? 'default max' : 'max override = ' + healthMaxOverride) + ')'); return; }
    try {
      var cur = hp.add(4).readFloat(), mx = hp.add(8).readFloat();
      pushLine('health = ' + cur.toFixed(1) + ' / ' + mx.toFixed(1) + (healthMaxOverride === null ? '  (default max)' : '  (max override = ' + healthMaxOverride + ')'));
    } catch (e) { pushLine('health: read failed'); }
  }

  // Best {inv,player}: the captured real player if we've seen a throw this session and it still validates,
  // else the chain. Using the real player's inventory makes the stack iteration land on the real stacks.
  function bestInvPlayer() {
    if (capPlayer && realPtr(capPlayer)) {
      try {
        var inv = capPlayer.add(0x10f8c).readPointer();
        if (realPtr(inv)) { var n = inv.add(0x30).readU32(); if (n >= 1 && n <= 400 && realPtr(inv.add(0x34).readPointer())) return { inv: inv, player: capPlayer }; }
      } catch (e) {}
    }
    return getInvPlayer();
  }
  // Refill + fully re-arm an item stack so it works even after hitting 0 (the game de-equips it and drops it
  // from the wheel at 0; a bare count write doesn't undo that). st=stack, ty=item type, val=target count,
  // mx=max, reequip=true to force-equip it (single-item sets only). Returns nothing.
  // ZFF2Inventory::AddItem @0x60a610 = the game's OWN pickup add. A vanilla floor pickup calls it repeatedly
  // and the shuriken stack (which persists at 0) refills to ONE entry — verified live. So to raise a count we
  // ADD the difference through AddItem (refreshes the wheel/display, restores an item even from 0); to lower
  // it we raw-write. NOTE: on a save whose inventory was corrupted by the old `set all 99` experiments this can
  // still show a 2nd entry — that's baked-in save corruption, not the method (vanilla stays a single stack).
  var AddItemFn = new NativeFunction(dcva(0x60a610), 'int', ['pointer', 'int', 'int'], 'thiscall');
  // Inventory spatial grid = m_SpatialInventory @inv+0x28C: +0 m_iWidth, +4 m_iHeight, +8 slotCount, +0xC =
  // ZStackIndex[] (0xC each: m_pStack, m_iX, m_iY). An item only DISPLAYS if it has a slot here. A "stuck" item
  // (count>0 but invisible — e.g. from a corrupted save) has a stack but no slot; adding a ZStackIndex at a free
  // cell fixes it. Verified live: restored a stuck shuriken. Returns true if it added a slot.
  function ensureInGrid(inv, st) {
    try {
      var sp = inv.add(0x28c);
      var W = sp.readS32(), H = sp.add(4).readS32(); if (W < 1 || W > 64 || H < 1 || H > 64) return false;
      var cnt = sp.add(8).readS32(); if (cnt < 0 || cnt >= 150) return false;
      var base = sp.add(0xc), occ = {};
      for (var k = 0; k < cnt; k++) { var e = base.add(k * 0xc); if (e.readPointer().equals(st)) return false; occ[e.add(4).readS32() + ',' + e.add(8).readS32()] = 1; }
      var fx = -1, fy = -1;
      for (var yy = 0; yy < H && fx < 0; yy++) { for (var xx = 0; xx < W; xx++) { if (!occ[xx + ',' + yy]) { fx = xx; fy = yy; break; } } }
      if (fx < 0) return false;                                    // grid full
      var ne = base.add(cnt * 0xc); ne.writePointer(st); ne.add(4).writeS32(fx); ne.add(8).writeS32(fy);
      sp.add(8).writeS32(cnt + 1);
      return true;
    } catch (e) { return false; }
  }
  function armStack(inv, player, st, ty, val, mx) {
    var target = (mx > 0) ? Math.min(val, mx) : val;
    if (ty === 73) { try { st.writeS32(target); } catch (e) {} return; }   // coins = currency counter, no grid slot / AddItem
    var cur = st.readS32();
    if (target > cur) {
      try { AddItemFn(inv, ty, target - cur); } catch (e) {}       // pickup-add the difference (count + refresh)
      try { if (st.readS32() < target) st.writeS32(target); } catch (e) {}   // fallback if it couldn't add it all
      try { inv.add(0x9a4 + ty).writeU8(1); } catch (e) {}         // m_abHasBeenCollected[type] = 1
      ensureInGrid(inv, st);                                       // make sure it has a display slot (un-stick)
    } else if (target < cur) {
      try { st.writeS32(target); } catch (e) {}                    // lower: raw write (0 = gone, as intended)
    }
    try { player.add(0x10878).writeU32(0); } catch (e) {}          // clear "just ran out" marker
  }
  function hookFov() {
    if (fovHooked) return;
    try {
      // 0x598b10: capture the live FOV field = [ecx+0x24]+0x58 (radians). Re-apply our override here.
      Interceptor.attach(dcva(0x598b10), {
        onEnter: function () { this.ecx = this.context.ecx; },
        onLeave: function () {
          try {
            var cfg = this.ecx.add(0x24).readU32();
            if (cfg < 0x100000) return;
            var a = ptr(cfg).add(0x58);
            var v = a.readFloat();
            if (v > 0.1 && v < 3.0) {
              fovAddr = a;
              if (origFovRad === null) origFovRad = v;
              if (fovRad !== null) { try { a.writeFloat(fovRad); } catch (e) {} }
            }
          } catch (e) {}
        },
      });
      // 0x4f7310 Camera::SetFOV: force our value onto the stack arg so the engine can't reset it.
      Interceptor.attach(dcva(0x4f7310), {
        onEnter: function () { if (fovRad !== null) { try { this.context.esp.add(4).writeFloat(fovRad); } catch (e) {} } },
      });
      fovHooked = true;
    } catch (e) {}
  }
  hookFov();
  var fovDegCur = null;   // last-applied fov in degrees (for relative `fov +/-N` stepping via binds)
  function setFovDeg(deg) { fovDegCur = deg; fovRad = deg * Math.PI / 180.0; if (fovAddr) { try { fovAddr.writeFloat(fovRad); } catch (e) {} } }
  function resetFov() { fovRad = null; fovDegCur = null; if (fovAddr && origFovRad !== null) { try { fovAddr.writeFloat(origFovRad); } catch (e) {} } }
  function curFovDeg() { if (fovDegCur !== null) return fovDegCur; if (origFovRad !== null) return origFovRad * 180 / Math.PI; return 60; }
  // Called by the launcher on startup with the saved value from globalUserSaveFile.
  rpc.exports.dcApplyFov = function (deg) { setFovDeg(deg); return { ok: true }; };

  /* ---------- Day/night SKYBOX swap (daynight night|day|reset|show) ----------
     Every level bakes its own global CameraBackgroundColor + fog curve into its .prp (no runtime
     day/night cycle exists at all in this game — see Tools' PRP dump: C01/C04/C10 each carry their
     own distinct bright color, C06_BridgeLake/C06_HauntedForrest/C07_Night_Castle all carry the
     EXACT SAME dark navy 0x0A1B2E, matching that they also share the same night backdrop textures).
     FIRST ATTEMPT (removed): hooking IDirect3DDevice9::Clear to override that background color live
     was a dead end two ways over — it corrupted unrelated Clear() calls for shadow maps/glow buffers
     (glitchy see-through + a full-screen glow), and even fixed to only touch the real backbuffer, it
     had NO visible effect at all: the sky you actually see is opaque backdrop MESH geometry (a
     painted mountains/stars card), which always overdraws the raw clear color before it reaches you.

     WORKING APPROACH: swap the actual skybox ART. C01's sky is two meshes sharing the day texture
     "C01_Backdrop_01" — live GPU capture (spawn_backdrop_probe.py) found DrawIndexedPrimitive
     signature (nv=41,pc=40) uniquely identifies one live texture pointer, and (nv=20,pc=20) + a
     2048x2048 GetLevelDesc identifies the other (the raw nv/pc pair alone is ambiguous — several
     unrelated small meshes share it). Rather than LockRect the ORIGINAL textures (risky: static level
     art is often a non-dynamic pool plain LockRect can't touch), this creates OUR OWN fresh
     D3DPOOL_MANAGED replacement texture (always lockable, since we made it), preloads it with a real
     night-sky composite decoded from C07_Night_Castle's own Stars_01 + Mountains_Wii_01 art (screen-
     blended + horizon-banded offline, see Tools/spawn_backdrop_swap.py), and hooks SetTexture
     (vtable 65) to substitute it in place of the original day-sky pointer whenever the game tries to
     bind it — the same "let the engine call its own code, just feed it a different value" trick
     already used for FOV. Scoped to C01 only for now (the two mesh signatures are C01-specific;
     generalizing to every level needs the same probe repeated per level). */
  var dnSubMap = {};                           // origPtr.toString() -> substitute IDirect3DTexture9*, keyed fresh per pointer (survives level reloads)
  var dnMipBuffers = null;                     // [ArrayBuffer,...] from daynight_night_mips.bin
  var dnTexDims = {};
  var dnActive = false;                        // user's on/off intent (persisted)
  function dnGetLevelDesc(texPtr) {
    try {
      var vt = texPtr.readPointer();
      var fn = new NativeFunction(vt.add(17 * PS).readPointer(), 'int', ['pointer', 'uint', 'pointer']);
      var buf = Memory.alloc(32);
      var hr = fn(texPtr, 0, buf);
      if (hr !== 0) return null;
      return [buf.add(24).readU32(), buf.add(28).readU32()];
    } catch (e) { return null; }
  }
  function dnMakeReplacementTexture(dev) {
    if (!dev || !dnMipBuffers) return null;
    try {
      var vt = dev.readPointer();
      var createTex = new NativeFunction(vt.add(23 * PS).readPointer(), 'int',
        ['pointer', 'uint', 'uint', 'uint', 'uint', 'uint', 'uint', 'pointer', 'pointer']);
      var ppTex = Memory.alloc(PS);
      var DXT1 = 0x31545844, MANAGED = 1;
      var hr = createTex(dev, 2048, 2048, dnMipBuffers.length, 0, DXT1, MANAGED, ppTex, ptr(0));
      if (hr !== 0) { log('daynight: CreateTexture failed hr=0x' + (hr >>> 0).toString(16)); return null; }
      var tex = ppTex.readPointer();
      var texVt = tex.readPointer();
      var lockRect = new NativeFunction(texVt.add(19 * PS).readPointer(), 'int', ['pointer', 'uint', 'pointer', 'pointer', 'uint']);
      var unlockRect = new NativeFunction(texVt.add(20 * PS).readPointer(), 'int', ['pointer', 'uint']);
      var w = 2048, h = 2048;
      for (var lvl = 0; lvl < dnMipBuffers.length; lvl++) {
        var lr = Memory.alloc(8);
        var hr2 = lockRect(tex, lvl, lr, ptr(0), 0);
        if (hr2 !== 0) { continue; }
        var pitch = lr.readS32(), pBits = lr.add(4).readPointer();
        var bw = Math.max(1, Math.ceil(w / 4)), bh = Math.max(1, Math.ceil(h / 4));
        var rowBytes = bw * 8;
        var srcU8 = new Uint8Array(dnMipBuffers[lvl]);
        for (var row = 0; row < bh; row++) {
          var chunk = srcU8.subarray(row * rowBytes, row * rowBytes + rowBytes);
          pBits.add(row * pitch).writeByteArray(chunk.buffer.slice(chunk.byteOffset, chunk.byteOffset + chunk.byteLength));
        }
        unlockRect(tex, lvl);
        w = Math.max(1, w >> 1); h = Math.max(1, h >> 1);
      }
      return tex;
    } catch (e) { log('daynight: makeReplacementTexture err ' + e); return null; }
  }
  function dnTryArm(dev, origTex) {
    if (!dnActive) return;
    var key = origTex.toString();
    if (dnSubMap[key]) return;
    var sub = dnMakeReplacementTexture(dev);
    if (sub) { dnSubMap[key] = sub; log('daynight: night sky armed'); }
  }
  function dnHook(dev) {
    var vt = dev.readPointer();
    var dnCurTex = ptr(0);
    Interceptor.attach(vt.add(65 * PS).readPointer(), { onEnter: function (a) {   // SetTexture(stage, tex)
      if (a[1].toInt32() !== 0) return;
      var tex = a[2];
      dnCurTex = tex;
      if (tex.isNull()) return;
      var key = tex.toString();
      if (dnActive && dnSubMap[key]) { a[2] = dnSubMap[key]; }
    }});
    Interceptor.attach(vt.add(82 * PS).readPointer(), { onEnter: function (a) {   // DrawIndexedPrimitive
      // Re-checked EVERY draw, not just once: reloading/restarting a level makes the engine build a
      // BRAND NEW GPU texture object for the sky (different pointer), so latching onto the first
      // pointer seen and never looking again (the original version of this) breaks on any reload --
      // dnTryArm/dnSubMap are keyed by pointer and already no-op instantly for one already armed, so
      // re-checking every draw is cheap and makes a reload just transparently arm the new pointer too.
      if (dnCurTex.isNull() || !dnActive) return;
      var texKey = dnCurTex.toString();
      if (dnSubMap[texKey]) return;
      var nv = a[4].toInt32(), pc = a[6].toInt32(), sig = nv + ',' + pc;
      if (sig === '41,40') { dnTryArm(dev, dnCurTex); return; }
      if (sig === '20,20') {
        if (!(texKey in dnTexDims)) dnTexDims[texKey] = dnGetLevelDesc(dnCurTex);
        var dims = dnTexDims[texKey];
        if (dims && dims[0] === 2048 && dims[1] === 2048) dnTryArm(dev, dnCurTex);
      }
    }});
  }
  function dnArmRecv() {
    recv('daynight_mipdata', function (msg, data) {
      try {
        var n = msg.levels, sizes = msg.sizes, bufs = [], off = 0;
        for (var i = 0; i < n; i++) { bufs.push(data.slice(off, off + sizes[i])); off += sizes[i]; }
        dnMipBuffers = bufs;
        log('daynight: night sky art received (' + n + ' mip levels)');
      } catch (e) { log('daynight mipdata err ' + e); }
      dnArmRecv();
    });
  }
  dnArmRecv();
  function setDaynight(on) {
    dnActive = on;   // the DrawIndexedPrimitive hook re-checks every draw, so this alone is enough --
                      // no need to proactively arm anything; it self-arms next time C01's sky draws.
  }
  function daynightStatus() {
    if (!dnActive) return 'daynight = day (default)';
    return Object.keys(dnSubMap).length ? 'daynight = night (armed)' : 'daynight = night (waiting for C01\'s sky to draw once)';
  }
  // Called by the launcher on startup with the saved bool from globalUserSaveFile.
  rpc.exports.dcApplyDaynight = function (on) { setDaynight(!!on); return { ok: true }; };

  /* ---------- POV / camera follow distance (pov <n>, reset pov) ----------
     THE field the working V.1.1 launcher writes (verified by diffing zoom out/in): the active camera
     profile's follow distance at [cam+0x540] + 0x4  (cam+0x540 = m_pActiveProfile = &cam+0x4ac, so
     this is cam+0x4b0). A single stable value -> reliable across ALL levels. Written each frame from
     the current player camera (validated +0x540 == &cam+0x4ac). Function-ENTRY hooks only -> load-safe.
     pov<n> = absolute distance (~600 default, 50-5000, bigger = farther). */
  var povDist = null, povOrig = null, povRestore = false, povHooked = false;
  function povApply(cam) {
    try {
      var prof = cam.add(0x540).readPointer();
      if (!prof.equals(cam.add(0x4ac))) return;            // not the player camera (profile self-ptr)
      if (povDist !== null) {
        if (povOrig === null) povOrig = prof.add(0x4).readFloat();   // remember the natural distance once
        prof.add(0x4).writeFloat(povDist);                 // the follow distance
      } else if (povRestore) {
        if (povOrig !== null) prof.add(0x4).writeFloat(povOrig);     // reset = put the default back
        povRestore = false;
      }
    } catch (e) {}
  }
  function hookPov() {
    if (povHooked) return;
    try {
      Interceptor.attach(dcva(0x62c710), { onEnter: function () { var c = this.context.ecx; if (povDist !== null || povRestore) povApply(c); if (camActive()) camApply(c); } });
      Interceptor.attach(dcva(0x62c3e0), { onEnter: function () { var c = this.context.ecx; if (povDist !== null || povRestore) povApply(c); if (camActive()) camApply(c); } });
      povHooked = true;
    } catch (e) {}
  }
  hookPov();
  function setPovDist(n) { povDist = n; }   // absolute distance (bigger = farther)
  function resetPov() { povDist = null; povRestore = true; }   // restore the original distance once
  function curPovDist() { if (povDist !== null) return povDist; if (povOrig !== null) return povOrig; return 600; }   // for relative `pov +/-N`
  rpc.exports.dcApplyPov = function (n) { setPovDist(n); return { ok: true }; };

  /* ---------- camera shoulder/focal offset (camera x<n> y<n> z<n>, reset camera) ----------
     Writable profile fields (same profile object as POV, [cam+0x540] == &cam+0x4ac):
       x -> focalX [prof+0x14] (shift sideways),  y -> focalY [prof+0x18] (shift up/down),
       z -> follow distance [prof+0x4] (shares the POV field; bigger = farther).
     Any subset, any order: 'camera x10', 'camera z600 x-5', etc. Applied each frame, load-safe. */
  var camX = null, camY = null, camZ = null, camOX = null, camOY = null, camOZ = null, camRestore = false;
  function camActive() { return camX !== null || camY !== null || camZ !== null || camRestore; }
  function camApply(cam) {
    try {
      var prof = cam.add(0x540).readPointer();
      if (!prof.equals(cam.add(0x4ac))) return;
      if (camX !== null) { if (camOX === null) camOX = prof.add(0x14).readFloat(); prof.add(0x14).writeFloat(camX); }
      if (camY !== null) { if (camOY === null) camOY = prof.add(0x18).readFloat(); prof.add(0x18).writeFloat(camY); }
      if (camZ !== null) { if (camOZ === null) camOZ = prof.add(0x4).readFloat(); prof.add(0x4).writeFloat(camZ); }
      if (camRestore) {
        if (camOX !== null) prof.add(0x14).writeFloat(camOX);
        if (camOY !== null) prof.add(0x18).writeFloat(camOY);
        if (camOZ !== null) prof.add(0x4).writeFloat(camOZ);
        camOX = camOY = camOZ = null; camRestore = false;
      }
    } catch (e) {}
  }
  function resetCamera() { camX = camY = camZ = null; camRestore = true; }
  // Called by the launcher on startup with the saved {x,y,z} from globalUserSaveFile (any may be null).
  rpc.exports.dcApplyCamera = function (o) {
    if (!o) return { ok: true };
    if (o.x !== null && o.x !== undefined) camX = o.x;
    if (o.y !== null && o.y !== undefined) camY = o.y;
    if (o.z !== null && o.z !== undefined) camZ = o.z;
    return { ok: true };
  };

  /* ---------- key binds (bind <key> <cmds> [, <cmds> ...]) ----------
     A bind maps a key to one or more command strings. Commands chain with ';' and RUN on each press.
     A top-level ',' makes it a CYCLE: each press runs the next group, wrapping around (2 groups = a
     toggle, e.g. "freecam enable , freecam disable"). Combined with relative commands (fov +/-N,
     pov +/-N, timescale +/-N) a single key can nudge a value up or down. Keys fire only while the
     console is CLOSED and the game is focused. C (open) and ESC (close) are reserved. Persisted to
     globalUserSaveFile as { keyname: rawString } and re-registered on launch. */
  var KEYVK = {   // bindable key name -> Win32 virtual-key code
    insert: 0x2D, del: 0x2E, 'delete': 0x2E, home: 0x24, end: 0x23, pageup: 0x21, pagedown: 0x22,
    up: 0x26, down: 0x28, left: 0x25, right: 0x27, space: 0x20, tab: 0x09, enter: 0x0D, backspace: 0x08,
    numplus: 0x6B, numminus: 0x6D, nummul: 0x6A, numdiv: 0x6F,
    f1: 0x70, f2: 0x71, f3: 0x72, f4: 0x73, f5: 0x74, f6: 0x75, f7: 0x76, f8: 0x77, f9: 0x78, f10: 0x79, f11: 0x7A, f12: 0x7B,
  };
  var RESERVED_VK = { 0x43: 'c (opens console)', 0x1B: 'esc (closes console)' };
  var BIND_KEY_NAMES = Object.keys(KEYVK).filter(function (k) { return k !== 'del'; }).sort();   // Tab-completion list (single source of truth = KEYVK)
  function keyToVk(name) {
    name = String(name || '').toLowerCase();
    if (name.length === 1) {
      var c = name.charCodeAt(0);
      if (c >= 0x61 && c <= 0x7a) return c - 0x20;        // a-z -> VK 0x41-0x5A
      if (c >= 0x30 && c <= 0x39) return c;               // 0-9 -> VK 0x30-0x39
      return null;
    }
    return KEYVK.hasOwnProperty(name) ? KEYVK[name] : null;
  }
  function vkToKey(vk) {
    if (vk >= 0x41 && vk <= 0x5A) return String.fromCharCode(vk + 0x20);
    if (vk >= 0x30 && vk <= 0x39) return String.fromCharCode(vk);
    for (var k in KEYVK) if (KEYVK[k] === vk && k !== 'del') return k;
    return 'vk' + vk.toString(16);
  }
  var binds = {};   // vk -> { key, groups: [{cmds,hold,interval},...], idx, activeIdx, holding, nextFire }
  function parseGroup(str) {   // one toggle group: optional leading `hold`, `;`-chain, trailing `wait <sec>`
    var s = str.trim(), hold = false, hm = s.match(/^hold\b\s*/i);
    if (hm) { hold = true; s = s.slice(hm[0].length); }   // `hold` is PER GROUP -> only this group repeats while held
    var interval = 100;                                   // default 0.1s between repeats
    var cmds = s.split(';').map(function (c) { return c.trim(); }).filter(function (c) {
      if (!c.length) return false;
      var wm = c.match(/^wait\s+([\d.]+)$/i);
      if (wm) { interval = Math.max(0, Math.round(parseFloat(wm[1]) * 1000)); return false; }   // sets the hold rate
      return true;
    });
    return { cmds: cmds, hold: hold, interval: interval };
  }
  function parseBind(rest) {
    return rest.split(',').map(parseGroup).filter(function (g) { return g.cmds.length; });
  }
  function runGroup(vk, idx) {   // run ONE toggle group's command chain (no advancing)
    var b = binds[vk]; if (!b) return;
    var g = b.groups[idx % b.groups.length];
    for (var i = 0; i < g.cmds.length; i++) {
      // binds are user-typed too, so the same set is withheld from them
      if (withheld(g.cmds[i].split(/\s+/)[0])) continue;
      runCommand(g.cmds[i]);   // runCommand is hoisted (function decl below)
    }
  }
  function bindsForSave() { var o = {}; for (var vk in binds) o[binds[vk].key] = binds[vk].raw; return o; }
  function saveBinds() { send({ type: 'dc_save', key: 'binds', value: bindsForSave() }); }

  /* ---------- autoexec: run a mod's console_autoexec.txt ----------
     Mod Studio can ship a console script inside a mod (console_autoexec.txt lands in the game folder).
     runtime_hooks.py reads it and posts it here. We hold it until the overlay is armed and a level has
     had a moment to settle, because commands like `bow` need the game's objects to exist. */
  var autoexecText = null, autoexecDone = false, autoexecTicks = 0;
  function autoexecRun(text) {
    var cmds = [];
    text.split(/\r?\n/).forEach(function (line) {
      var code = line.replace(/\/\/.*$/, '').replace(/#.*$/, '').trim();
      if (!code) return;
      code.split(';').forEach(function (c) { c = c.trim(); if (c) cmds.push(c); });
    });
    if (!cmds.length) { log('autoexec: nothing to run'); return; }
    log('autoexec: running ' + cmds.length + ' command(s)');
    try { runSequence(cmds, 0); } catch (e) { log('autoexec err ' + e); }
  }
  function armAutoexec() {
    try {
      recv('autoexec', function (m) {
        autoexecText = (m && m.text) || '';
        log('autoexec: received ' + autoexecText.split(/\r?\n/).length + ' line(s)');
        armAutoexec();                       // re-arm for a possible second post
      });
    } catch (e) { log('autoexec arm err ' + e); }
  }
  armAutoexec();
  function listBinds() {   // shared by `bind` (no args) and `show binds`
    var keys = Object.keys(binds);
    if (!keys.length) { pushLine('no binds set.  usage: bind <key> <cmd> [; <cmd>] [, <cmd> ...]'); return; }
    pushLine('binds (' + keys.length + '):');
    for (var i = 0; i < keys.length; i++) pushLine('  ' + binds[keys[i]].key + '  ->  ' + binds[keys[i]].raw);
  }
  function registerBind(key, rest) {   // returns [ok, message]
    var vk = keyToVk(key);
    if (vk === null) return [false, 'unknown key: ' + key + '  (a-z, 0-9, or insert/home/end/pageup/pagedown/f1-f12/up/down/left/right/space/tab/numplus/numminus)'];
    if (RESERVED_VK[vk]) return [false, 'key reserved: ' + RESERVED_VK[vk]];
    var raw = rest.trim();
    var groups = parseBind(raw);
    if (!groups.length) return [false, 'nothing to bind'];
    binds[vk] = { key: vkToKey(vk), raw: raw, groups: groups, idx: 0, activeIdx: 0, holding: false, nextFire: 0 };
    var desc = groups.map(function (g) {
      return (g.hold ? 'hold ' : '') + g.cmds.join(' ; ') + (g.hold ? ' @' + (g.interval / 1000) + 's' : '');
    }).join('  |  ');
    return [true, 'bound ' + vkToKey(vk) + ' -> ' + desc];
  }
  // Launcher calls this on startup with the saved { keyname: rawString } map.
  rpc.exports.dcApplyBinds = function (map) {
    binds = {};
    if (map) for (var key in map) { try { registerBind(key, String(map[key])); } catch (e) {} }
    return { ok: true, count: Object.keys(binds).length };
  };

  var S = {
    open: false, input: '', lines: ['Mini Ninjas dev terminal', 'C open   ESC close'],
    sw: 1920, sh: 1080,       // a GUESS until the backbuffer is read (screenFromSurface)
    mouseDev: null, kbdDev: null, dev: null, bb: null, font: null, drawText: null,
    getBB: null, getRT: null, hooked: false, poll: false, kbdFlush: 0,
    // mouse cursor (driven by the blocked DI mouse deltas), scrollback offset, char-level selection
    vx: 960, vy: 540, scroll: 0, layout: null, charW: 9, charH: 18,
    selA: null, selB: null, dragging: false, lmbPrev: false, lastClickT: 0, lastClickX: 0, lastClickY: 0,
  };

  /* ---------- clipboard (so the user can copy selected panel lines) ---------- */
  var K32 = Process.getModuleByName('kernel32.dll');
  var GlobalAlloc = new NativeFunction(K32.getExportByName('GlobalAlloc'), 'pointer', ['uint', 'uint']);
  var GlobalLock = new NativeFunction(K32.getExportByName('GlobalLock'), 'pointer', ['pointer']);
  var GlobalUnlock = new NativeFunction(K32.getExportByName('GlobalUnlock'), 'int', ['pointer']);
  var OpenClipboard = new NativeFunction(U.getExportByName('OpenClipboard'), 'int', ['pointer']);
  var EmptyClipboard = new NativeFunction(U.getExportByName('EmptyClipboard'), 'int', []);
  var SetClipboardData = new NativeFunction(U.getExportByName('SetClipboardData'), 'pointer', ['uint', 'pointer']);
  var GetClipboardData = new NativeFunction(U.getExportByName('GetClipboardData'), 'pointer', ['uint']);
  var CloseClipboard = new NativeFunction(U.getExportByName('CloseClipboard'), 'int', []);
  function setClipboard(text) {
    try {
      var bytes = (text.length + 1) * 2;
      var h = GlobalAlloc(2 /*GMEM_MOVEABLE*/, bytes);
      if (h.isNull()) return;
      var p = GlobalLock(h);
      Memory.copy(p, Memory.allocUtf16String(text), bytes);
      GlobalUnlock(h);
      if (OpenClipboard(ptr(0))) {
        EmptyClipboard();
        SetClipboardData(13 /*CF_UNICODETEXT*/, h);
        CloseClipboard();
      }
    } catch (e) {}
  }
  function getClipboard() {
    var out = '';
    try {
      if (OpenClipboard(ptr(0))) {
        var h = GetClipboardData(13 /*CF_UNICODETEXT*/);
        if (!h.isNull()) { var p = GlobalLock(h); if (!p.isNull()) { try { out = p.readUtf16String() || ''; } catch (e) {} GlobalUnlock(h); } }
        CloseClipboard();
      }
    } catch (e) {}
    return out;
  }
  // DIK scancodes for keys whose held-state we release on open (W A S D Space LShift LCtrl + arrows)
  var DIK_MOVE = [0x11, 0x1E, 0x1F, 0x20, 0x39, 0x2A, 0x1D, 0xC8, 0xCB, 0xCD, 0xD0];

  /* ---------- Win32 keyboard block (S.poll lets our own C/ESC/typing reads through) ---------- */
  function hookWin32Keys() {
    Interceptor.attach(U.getExportByName('GetAsyncKeyState'), { onLeave: function (r) { if (S.open && !S.poll) r.replace(ptr(0)); } });
    Interceptor.attach(U.getExportByName('GetKeyState'), { onLeave: function (r) { if (S.open) r.replace(ptr(0)); } });
    Interceptor.attach(U.getExportByName('GetKeyboardState'), {
      onEnter: function (a) { this.buf = a[0]; },
      onLeave: function () { if (S.open && this.buf) { try { for (var i = 0; i < 256; i++) this.buf.add(i).writeU8(0); } catch (e) {} } },
    });
  }
  hookWin32Keys();

  /* ---------- DirectInput capture + block (mouse camera + buffered keyboard) ---------- */
  var GUID0 = [0x60, 0x2b, 0x1d, 0x6f, 0xa0, 0xd5, 0xcf, 0x11, 0xbf, 0xc7, 0x44, 0x45, 0x53, 0x54, 0x00, 0x00];
  function isMouse(p) { try { for (var i = 0; i < 16; i++) { if (p.add(i).readU8() !== GUID0[i]) return false; } return true; } catch (e) { return false; } }
  function isKbd(p) { try { if (p.readU8() !== 0x61) return false; for (var i = 1; i < 16; i++) { if (p.add(i).readU8() !== GUID0[i]) return false; } return true; } catch (e) { return false; } }
  function hookDIDev(dev, which) {
    var vt = dev.readPointer(), gds = vt.add(9 * PS).readPointer(), gdd = vt.add(10 * PS).readPointer();
    Interceptor.attach(gds, {
      onEnter: function (a) { this.self = a[0]; this.cb = a[1].toUInt32(); this.lpv = a[2]; },
      onLeave: function () {
        if (!S.open) return;
        if (which === 'm' && this.self.equals(S.mouseDev)) {
          try {
            var cb = this.cb, lpv = this.lpv;
            // DIMOUSESTATE: lX(0) lY(4) lZ(8 wheel) rgbButtons[](12..). Drive our cursor + scroll +
            // line selection from the deltas BEFORE we zero them so the game's camera stays frozen.
            // Only when the game is the active window (don't react to mouse while you're in another app).
            if (S.focused !== false) {
            if (cb >= 8) {
              S.vx = Math.max(0, Math.min(S.sw, S.vx + lpv.readS32()));
              S.vy = Math.max(0, Math.min(S.sh, S.vy + lpv.add(4).readS32()));
            }
            if (cb >= 12) {
              var dz = lpv.add(8).readS32();
              if (dz !== 0) {
                if (plInList()) plScroll += (dz > 0 ? -1 : 1);   // scroll the preset list
                else S.scroll += (dz > 0 ? 3 : -3);
              }
            }
            if (cb >= 13) {
              var lmb = (lpv.add(12).readU8() & 0x80) !== 0;
              if (lmb && !S.lmbPrev && (qsMouse(true, false) || plMouse(true, false))) {
                S.lmbPrev = lmb;                             // slider grabbed this click
              } else if (lmb && S.lmbPrev && (plDrag >= 0 || qsDrag >= 0)) {
                if (qsDrag >= 0) qsMouse(false, true); else plMouse(false, true);   // dragging a slider
                S.lmbPrev = lmb;
              } else if (lmb && !S.lmbPrev) {                 // button down
                var now = Date.now();
                var dbl = (now - S.lastClickT < 400) && Math.abs(S.vx - S.lastClickX) < 8 && Math.abs(S.vy - S.lastClickY) < 8;
                if (dbl) {                                   // double-click -> select whole line
                  var dl = lineAtCursor();
                  if (dl >= 0) { S.selA = { l: dl, c: 0 }; S.selB = { l: dl, c: S.lines[dl].length }; }
                  S.dragging = false;
                } else {                                     // start char selection
                  var hp = hitPoint(); S.selA = hp; S.selB = hp; S.dragging = !!hp;
                }
                S.lastClickT = now; S.lastClickX = S.vx; S.lastClickY = S.vy;
              } else if (lmb && S.lmbPrev && S.dragging) {    // drag -> extend
                var hp2 = hitPoint(); if (hp2) S.selB = hp2;
              } else if (!lmb && S.lmbPrev) { S.dragging = false; plDrag = -1; qsDrag = -1; }
              S.lmbPrev = lmb;
            }
            }
            lpv.writeByteArray(new Array(cb).fill(0));
          } catch (e) {}
        }
        else if (which === 'k' && this.self.equals(S.kbdDev)) { try { this.lpv.writeByteArray(new Array(this.cb).fill(0)); } catch (e) {} }
      },
    });
    Interceptor.attach(gdd, {
      onEnter: function (a) { this.self = a[0]; this.stride = a[1].toUInt32(); this.buf = a[2]; this.cnt = a[3]; this.capIn = (a[3].isNull() ? 0 : a[3].readU32()); },
      onLeave: function () {
        if (S.open && ((which === 'm' && this.self.equals(S.mouseDev)) || (which === 'k' && this.self.equals(S.kbdDev)))) {
          try {
            // On open, deliver synthetic key-UP events so the game releases keys held across the
            // open (it latches DI buffered key-state; otherwise W keeps walking, no release event).
            if (which === 'k' && S.kbdFlush > 0 && this.buf && !this.buf.isNull() && this.capIn > 0 && this.stride >= 16) {
              var n = Math.min(DIK_MOVE.length, this.capIn);
              for (var i = 0; i < n; i++) { var o = this.buf.add(i * this.stride); o.writeU32(DIK_MOVE[i]); o.add(4).writeU32(0); o.add(8).writeU32(0); o.add(12).writeU32(i + 1); }
              if (this.cnt && !this.cnt.isNull()) this.cnt.writeU32(n);
              S.kbdFlush--; return;
            }
            this.cnt.writeU32(0);
          } catch (e) {}
        }
      },
    });
  }
  function hookDInput() {
    var dm = Process.findModuleByName('dinput8.dll'); if (!dm) return false;
    var di = dm.findExportByName('DirectInput8Create'); if (!di) return false;
    Interceptor.attach(di, {
      onEnter: function (a) { this.ppv = a[3]; },
      onLeave: function () {
        try {
          var idi = this.ppv.readPointer(); var cd = idi.readPointer().add(3 * PS).readPointer();
          /* THE DEVICE SCAN. At startup the game asks DirectInput for every input device on
             the machine, and that walk was 40 of the 41 seconds before the window appeared.
             Measured device by device from outside the game: opening each HID device and reading
             its attributes costs 0 ms, but asking a device for its NAME blocks five seconds on
             each of the five HID collections of this Corsair keyboard, which never answers.
             DirectInput asks for a product and a manufacturer string per device, so ~10 s each.
             Steam is fast for the same reason it always was: Steam Input answers the enumeration
             itself and never touches those collections.
             So the enumeration is left to run IN FULL -- cutting it short killed the game twice,
             because it uses the list it gets back -- and only the two name lookups are failed.
             Returning FALSE is a documented outcome DirectInput already handles: it names the
             device from the registry instead. The stubs are armed only while EnumDevices is on
             the stack, so nothing else in the process ever sees a failed lookup, and
             HidD_GetXxxString(HANDLE,PVOID,ULONG) is a plain stdcall export rather than a COM
             method -- the ABI trap behind the earlier crash. Tested by Tools/test_hid_name_stub.py,
             which runs the text between the markers below in a throwaway process. */
          /* HID-NAME-STUB:BEGIN */
          if (typeof DC_SKIP_DI_ENUM !== 'undefined' && DC_SKIP_DI_ENUM) {
            try {
              if (!S.hidStubs) {
                // x64 has a single calling convention and rejects an explicit abi; the game is x86.
                var hnAbi = (Process.arch === 'ia32') ? 'stdcall' : null;
                var hnMake = function (f) {
                  return hnAbi
                    ? new NativeCallback(f, 'uint8', ['pointer', 'pointer', 'uint32'], hnAbi)
                    : new NativeCallback(f, 'uint8', ['pointer', 'pointer', 'uint32']);
                };
                var hnMod = null;
                try { hnMod = Process.getModuleByName('hid.dll'); }
                catch (e) { try { hnMod = Module.load('hid.dll'); } catch (e2) { } }
                var hnStubs = [];
                // Only the two NAME lookups. The serial number is left alone: device identity is
                // not something to improvise with.
                ['HidD_GetProductString', 'HidD_GetManufacturerString'].forEach(function (n) {
                  var q = null;
                  try { q = hnMod && hnMod.findExportByName(n); } catch (e) { }
                  if (!q && Module.getGlobalExportByName) {
                    try { q = Module.getGlobalExportByName(n); } catch (e) { }
                  }
                  if (q) hnStubs.push({ ptr: q, fn: hnMake(function () { return 0; }) });  // FALSE
                });
                S.hidStubs = hnStubs;
                S.hidDepth = 0;
              }
              if (!S.hidArmed && S.hidStubs.length) {
                S.hidArmed = 1;
                // ATTACH, never replace: EnumDevices is a COM method (__thiscall on x86).
                var edp = idi.readPointer().add(4 * PS).readPointer();
                Interceptor.attach(edp, {
                  onEnter: function () {
                    try {
                      if (S.hidDepth++ > 0) return;
                      S.hidStubs.forEach(function (s) { Interceptor.replace(s.ptr, s.fn); });
                      Interceptor.flush();
                    } catch (e) { }
                  },
                  onLeave: function () {
                    try {
                      if (--S.hidDepth > 0) return;
                      S.hidDepth = 0;
                      S.hidStubs.forEach(function (s) { Interceptor.revert(s.ptr); });
                      Interceptor.flush();
                    } catch (e) { }
                  },
                });
                log('input scan: device names skipped during enumeration (saves ~40s here)');
              }
            } catch (e) { log('input scan: left alone (' + e + ')'); }
          }
          /* HID-NAME-STUB:END */

          Interceptor.attach(cd, {
            onEnter: function (a) { this.m = isMouse(a[1]); this.k = isKbd(a[1]); this.out = a[2]; },
            onLeave: function () {
              try {
                var d = this.out.readPointer(); if (d.isNull()) return;
                if (this.m && !S.mouseDev) { S.mouseDev = d; hookDIDev(d, 'm'); log('mouse captured'); }
                else if (this.k && !S.kbdDev) { S.kbdDev = d; hookDIDev(d, 'k'); log('keyboard captured'); }
              } catch (e) {}
            },
          });
        } catch (e) {}
      },
    });
    return true;
  }

  /* ---------- D3DX font (state-safe text path) ---------- */
  var D3DXCreateFontW = null;
  function loadD3DX() {
    if (D3DXCreateFontW) return true;
    var LL = new NativeFunction(Process.getModuleByName('kernel32.dll').getExportByName('LoadLibraryW'), 'pointer', ['pointer']);
    var names = ['d3dx9_43.dll', 'd3dx9_42.dll', 'd3dx9_41.dll', 'd3dx9_40.dll', 'd3dx9_39.dll', 'd3dx9_38.dll', 'd3dx9_37.dll'];
    for (var i = 0; i < names.length; i++) {
      try { LL(Memory.allocUtf16String(names[i])); } catch (e) {}
      var m = Process.findModuleByName(names[i]); if (!m) continue;
      var e = m.findExportByName('D3DXCreateFontW'); if (!e) continue;
      // (dev,Height,Width,Weight,MipLevels,Italic,CharSet,OutPrec,Quality,PitchFamily,FaceName,*ppFont)
      D3DXCreateFontW = new NativeFunction(e, 'int', ['pointer', 'int', 'uint', 'uint', 'uint', 'int', 'uint', 'uint', 'uint', 'uint', 'pointer', 'pointer']);
      log('d3dx loaded: ' + names[i]); return true;
    }
    return false;
  }
  function ensureFont(dev) {
    if (S.font) return true;
    if (!loadD3DX()) { if (!S._noDx) { S._noDx = 1; log('no d3dx9 found'); } return false; }
    var pp = Memory.alloc(PS);
    var face = Memory.allocUtf16String('Consolas');
    var h = Math.max(14, Math.floor(S.sh / 56));   // ~18px at 1080p, scales with res
    var hr = D3DXCreateFontW(dev, h, 0, 400, 1, 0, 1, 0, 0, 0, face, pp);
    if (hr !== 0) { if (!S._fontErr) { S._fontErr = 1; log('CreateFont hr=0x' + (hr >>> 0).toString(16)); } return false; }
    S.font = pp.readPointer();
    // ID3DXFont::DrawTextW = vtable index 15. (this,pSprite,pString,Count,pRect,Format,Color)->INT
    S.drawText = new NativeFunction(S.font.readPointer().add(15 * PS).readPointer(), 'int', ['pointer', 'pointer', 'pointer', 'int', 'pointer', 'uint', 'uint']);
    // ID3DXFont::GetTextMetricsW = vtbl 7 -> TEXTMETRICW (tmHeight@0, tmAveCharWidth@20). Consolas is
    // monospace so tmAveCharWidth is the exact glyph advance — needed to map cursor X to a char column.
    try {
      var gtm = new NativeFunction(S.font.readPointer().add(7 * PS).readPointer(), 'int', ['pointer', 'pointer']);
      var tm = Memory.alloc(64);
      if (gtm(S.font, tm)) { S.charH = tm.readS32() || h; var cw = tm.add(20).readS32(); if (cw > 0) S.charW = cw; }
    } catch (e) {}
    if (!S.charW || S.charW <= 0) S.charW = Math.max(5, Math.floor(h * 0.5));
    log('font ready (h=' + h + ', charW=' + S.charW + ')'); return true;
  }
  var DT_NOCLIP = 0x100;
  function rect(x, y) { var r = Memory.alloc(16); r.writeS32(x); r.add(4).writeS32(y); r.add(8).writeS32(x + 4000); r.add(12).writeS32(y + 80); return r; }
  function text(str, x, y, color) {
    var ws = Memory.allocUtf16String(str);
    S.drawText(S.font, ptr(0), ws, -1, rect(x + 1, y + 1), DT_NOCLIP, 0xFF000000);  // shadow
    S.drawText(S.font, ptr(0), ws, -1, rect(x, y), DT_NOCLIP, color);               // text
  }
  // Which scrollback line index is under the cursor (uses the layout stored by render()). -1 = none.
  function lineAtCursor() {
    var L = S.layout;
    if (!L) return -1;
    var idx = Math.floor((S.vy - L.firstY) / L.lh);
    if (idx < 0) return -1;
    var li = L.start + idx;
    if (li < 0 || li >= S.lines.length) return -1;
    return li;
  }
  // {line, col} char position under the cursor (col clamped to the line length). null if off the text.
  function hitPoint() {
    var l = lineAtCursor();
    if (l < 0) return null;
    var len = S.lines[l].length;
    var c = Math.round((S.vx - 24) / S.charW);
    if (c < 0) c = 0; if (c > len) c = len;
    return { l: l, c: c };
  }
  // selection ordered start..end in reading order, or null
  function selOrdered() {
    if (!S.selA || !S.selB) return null;
    var a = S.selA, b = S.selB;
    return (a.l < b.l || (a.l === b.l && a.c <= b.c)) ? [a, b] : [b, a];
  }
  /* ---------- command autocomplete (CS-style: live suggestion list, Tab to complete/cycle) ---------- */
  /* WHAT THIS RELEASE EXPOSES.
     The console has grown thirteen commands since 1.9 that are not part of the released feature
     set -- they are development instruments (world surgery, health and stamina tuning, the bow
     accuracy rig, the glow probe) and several of them can leave a level in a state the game never
     intended. A release ships 1.9's command set, so these are WITHHELD: typing one is answered as
     an unknown command and it does not appear in the autocomplete.

     Withholding is applied to what a PERSON types -- the Enter key and key binds -- and not to
     runCommand itself, because the launcher drives the console programmatically: `spawn platform`
     is how a baked platform's position is handed over at startup, and Mod Studio's Build & Play
     calls `load <scene>`. Gating runCommand would have broken both, which is the trap here: the
     same function serves the user and the machine.

     Set RELEASE_COMMANDS_ONLY to false to get them all back in a development build. */
  // false in the DEV launcher: this is the build we work in, and withholding `world` and
  // `spawn` from it blocks the very commands the current work needs (`world beam`
  // answered "unknown command: world"). A release build sets it back to true.
  var RELEASE_COMMANDS_ONLY = false;
  var WITHHELD_COMMANDS = ['bow', 'cap', 'damagetakenmultiplier', 'daynight', 'glow',
                           'hardcoremode', 'heal', 'maxhealth', 'player', 'quality', 'spawn',
                           'stamina', 'world'];
  function withheld(name) {
    return RELEASE_COMMANDS_ONLY &&
           WITHHELD_COMMANDS.indexOf(String(name || '').trim().toLowerCase()) >= 0;
  }

  var COMMANDS = ['help', 'clear', 'fov', 'pov', 'camera', 'reset', 'show', 'items', 'set', 'cap', 'load', 'servers', 'join', 'test_level', 'bow', 'matprobe', 'light', 'shading', 'quality', 'lod', 'glow', 'stamina', 'damagetakenmultiplier', 'maxhealth', 'heal', 'hardcoremode', 'restart', 'checkpoint', 'freecam', 'max_fps', 'daynight', 'bind', 'unbind', 'player', 'world', 'spawn', 'geompool', 'geomfree', 'geomdesc', 'p2', 'ghost', 'chardisp', 'bodyprim', 'bodyanim', 'bodygait', 'bodyclip', 'bodypeace', 'peace', 'tunefind', 'samurai', 'timestop'];
  var SUBCMDS = { bow: ['scope', 'noscope', 'enemy', 'arrows', 'speed', 'native', 'manual', 'accuracy', 'all', 'player', 'off', 'show', 'debug'], reset: ['all', 'fov', 'pov', 'camera', 'max_fps', 'bow', 'stamina', 'damagetakenmultiplier', 'maxhealth', 'hardcoremode', 'daynight', 'binds'], stamina: ['drain', 'recover', 'delay', 'show', 'off'], damagetakenmultiplier: ['show', 'off'], maxhealth: ['show', 'reset'], heal: ['full'], hardcoremode: ['enable', 'disable'], matprobe: ['start', 'show', 'find', 'reset', 'stop'], set: ['all'].concat(ITEM_NAME_LIST), cap: ['all'].concat(ITEM_NAME_LIST), load: LEVEL_LIST, freecam: ['enable', 'disable'], max_fps: ['reset'], daynight: ['day', 'night', 'dusk', 'reset', 'show'], bind: BIND_KEY_NAMES, unbind: ['all'].concat(BIND_KEY_NAMES), show: ['fov', 'pov', 'camera', 'bow', 'stamina', 'damagetakenmultiplier', 'maxhealth', 'hardcoremode', 'daynight', 'binds', 'all'], glow: ["sword", "swing", "scan", "base", "show", "all", "on"], entity: ['lighting'], shading: ['on','off','reset','all','only','save','delete','list','probe','cull','alpha','effects','additive','dump'], quality: ['settings'], lod: ['best','sample','seen','off'], player: ['position'] , position: ['on','off','scan','show','tp','nudge','save','goto','marks','forget','source','usesrc','watch','self','api'] };
  var compIdx = 0;   // selection into the live suggestion list (Up/Down move it, Tab accepts)
  function completionCtx() {
    var input = S.input;
    var sp = input.lastIndexOf(' ');
    var word = (sp < 0) ? input : input.slice(sp + 1);           // the word being typed (last token)
    var base = (sp < 0) ? '' : input.slice(0, sp + 1);           // everything before that word
    var done = base.split(/\s+/).filter(Boolean);                // completed tokens before the current word
    var first = (done[0] || '').toLowerCase();
    var cands;
    if (done.length === 0) cands = COMMANDS.filter(function (c) { return !withheld(c); });
    else if (done.length === 1) cands = (first === 'load')
      ? LEVEL_LIST.concat(CUSTOM_LEVELS)                       // your own levels too
      : (SUBCMDS[first] || []);                                // first argument (level, key, item...)
    else if (first === 'bind') cands = COMMANDS;                 // bind <key> <command...> -> the command to bind
    else cands = [];
    var lw = word.toLowerCase(), list = [];
    for (var i = 0; i < cands.length; i++) if (cands[i].toLowerCase().indexOf(lw) === 0) list.push(cands[i]);
    return { base: base, word: word, list: list };
  }
  function render(dev) {
    if (!ensureFont(dev)) return;
    try {
      var panelH = Math.max(160, Math.floor(S.sh * 0.40));
      var top = S.sh - panelH;
      var lh = Math.max(16, Math.floor(S.sh / 60));
      var y = top + 10;
      text('MN DEV TERMINAL', 24, y, 0xFF8AB4F8); y += lh + 4;
      var firstY = y;
      var maxLines = Math.floor((panelH - 60) / lh);
      var maxScroll = Math.max(0, S.lines.length - maxLines);
      if (S.scroll < 0) S.scroll = 0; if (S.scroll > maxScroll) S.scroll = maxScroll;
      var start = Math.max(0, S.lines.length - maxLines - S.scroll);
      S.layout = { firstY: firstY, lh: lh, start: start };               // for mouse hit-testing
      var ord = selOrdered();
      for (var i = start; i < S.lines.length && (i - start) < maxLines; i++) {
        var ln = S.lines[i];
        text(ln, 24, y, 0xFFC8C8C8);
        if (ord && i >= ord[0].l && i <= ord[1].l) {                     // overlay selected chars in gold
          var c0 = (i === ord[0].l) ? ord[0].c : 0;
          var c1 = (i === ord[1].l) ? ord[1].c : ln.length;
          if (c1 > c0) text(ln.substring(c0, c1), 24 + Math.round(c0 * S.charW), y, 0xFFFFE08A);
        }
        y += lh;
      }
      if (S.scroll > 0) text('-- scrolled ' + S.scroll + ' --', S.sw - 200, top + 10, 0xFF6A6A6E);
      var caret = ((Date.now() / 500 | 0) % 2) ? '_' : ' ';
      var iy = S.sh - lh - 12;
      // Syntax highlight the input: recognised command in blue, its sub-word in yellow, numbers in green.
      (function () {
        var px = 24;
        text(']', px, iy, 0xFF6A6A6E); px += 2 * S.charW;
        var toks = S.input.split(' '), cmdOk = COMMANDS.indexOf((toks[0] || '').toLowerCase()) >= 0;
        var subs = (SUBCMDS[(toks[0] || '').toLowerCase()] || []);
        for (var i = 0; i < toks.length; i++) {
          var t = toks[i], col = 0xFFE8E8E8;
          if (i === 0) col = cmdOk ? 0xFF8AB4F8 : (t.length ? 0xFFF08A8A : 0xFFE8E8E8);   // blue = known, red = unknown
          else if (cmdOk && /^-?\d+(\.\d+)?$/.test(t)) col = 0xFF9AE68A;                   // green = number
          else if (cmdOk && (subs.indexOf(t.toLowerCase()) >= 0 || ['accuracy','scope','noscope','enemy','arrows','speed','native','manual','all','player','off','show','debug'].indexOf(t.toLowerCase()) >= 0)) col = 0xFFFFE08A;
          if (t.length) text(t, px, iy, col);
          px += (t.length + 1) * S.charW;
        }
        text(caret, px - S.charW, iy, 0xFFE8E8E8);
      })();
      // autocomplete suggestion list (drawn above the input line, CS-style)
      var cc = completionCtx(); var showList = cc.list;
      if (compIdx >= showList.length) compIdx = 0;
      var showSel = compIdx;
      if (S.input.length > 0 && showList.length) {
        var maxShow = Math.min(showList.length, 8);
        for (var si = 0; si < maxShow; si++) {
          var yy = iy - lh * (maxShow - si);
          var isSel = (si === (showSel % showList.length));
          text((isSel ? '► ' : '   ') + showList[si], 40, yy, isSel ? 0xFFFFE08A : 0xFF9AA0A6);
        }
        text('↑↓ Tab', S.sw - 120, iy - lh, 0xFF6A6A6E);
      }
      ltRollCounters();                                            // per-frame write stats
      plDraw();                                                    // live lighting sliders
      qsDraw();                                                    // quality settings panel
      text('►', S.vx, S.vy, 0xFFFFFFFF);                            // mouse cursor
      if (!S._drew) { S._drew = 1; log('TEXT DREW OK (overlay live)'); }
    } catch (e) { if (!S._derr) { S._derr = 1; log('draw err ' + e); } }
  }

  /* ---------- EndScene hook: draw only on the backbuffer pass (single, no race) ---------- */
  function bindDev(dev) {
    if (S.dev && S.dev.equals(dev)) return;
    var vt = dev.readPointer();
    S.getBB = new NativeFunction(vt.add(18 * PS).readPointer(), 'int', ['pointer', 'uint', 'uint', 'uint', 'pointer']); // GetBackBuffer
    S.getRT = new NativeFunction(vt.add(38 * PS).readPointer(), 'int', ['pointer', 'uint', 'pointer']);                 // GetRenderTarget
    S.dev = dev;
    mpInstall(dev);
    ltInstall(dev);
  }

  /* ---------- matprobe: which GPU texture / mesh is really behind a texture slot ----------
     Answers two questions live: (a) is Hiro's sword texture the SAME GPU resource as the enemy
     samurai's (already known from the .MAT file: one material, `Weapons/Sword_Ninja_01_WPN_LN`,
     shared) — confirms whether a per-consumer fix even needs a runtime distinction or just a file
     one; (b) which mesh actually uses the backpack-sized texture (283v/276t is chunk 10544's
     signature) — settles whether the "Pack" identification is right or wrong.
     Reuses the exact technique proven in Tools/spawn_anim_record.py: SetTexture (vtable idx 65) to
     see what's bound on stage 0, then DrawIndexedPrimitive (idx 82) whose NumVertices/PrimitiveCount
     args (a[4]/a[6]) are an exact per-mesh signature — no position math, no ambiguity. */
  var MP_DIM_SETS = { sword: [[256, 128], [128, 256]], pack: [[1024, 1024]] };
  var mpTexDims = {}, mpLastStage0 = null, mpHits = {}, mpActive = false, mpBudget = 0, mpInstalled = false;

  /* ---------- glow toggle: skip the sword's additive glow / swing-trail draws ----------
     The sword's glow pass + trail (Sword_Trail_Assassin / Weapon_Swipe_Yellow, WeaponEffect_Swipe,
     Magic_White_Surface) are all rendered with ADDITIVE blend (destblend = D3DBLEND_ONE). We track
     blend state via SetRenderState (idx 57) and, when glow is off, zero the PrimitiveCount (a[6]=0)
     of the matching additive draw so it renders nothing — safe (draws less, never crashes).
     glowMode: 0 off(normal) · 1 skip sig · 2 skip ALL additive · 3 scan(log only, identify the sig). */
  // TWO independent toggles, each a set of draw SIGNATURES to hide (additive draws only).
  // sig = "nv,pc" (DrawIndexedPrimitive idx 82) or "dp,pc" (DrawPrimitive idx 81). The proto
  // (ZFFActor::ActivateWeaponTrail -> ZTrailsController::RegisterTrail) shows the swing trail is a
  // dynamic ribbon = a dedicated render object, so it comes through DrawPrimitive ("dp,*").
  //   glow sword  -> the blade's own additive glow pass (Sword_Ninja_INV on the sword geometry)
  //   glow swing  -> the swing trail + swipe that follows the sword
  // Wildcards: "dp,*" = every additive DrawPrimitive (non-indexed) draw, "dip,*" = every additive
  // DrawIndexedPrimitive draw. The swing trail is a dynamic ribbon, so it comes through DrawPrimitive —
  // "dp,*" is therefore a much better default for `glow swing` than any guessed vertex signature.
  // Both toggles REMOVE something, and both default to off (= vanilla look):
  //   glow sword off -> the sword stops glowing while swinging (the game's attack glow is suppressed)
  //   glow swing off -> the trail that follows the sword is suppressed
  var glowSwordHide = false, glowSwingHide = false, glowScan = false, glowAllHide = false;
  // Blade glow = the ADDITIVE draw of the sword geometry (Sword_Ninja_INV pass) plus the attack-frame
  // glow-blade card (chunk 319, Magic_White_Surface). Both use the sword's own vert/tri counts, so the
  // signature is model-dependent: 244,205 + 63,37 = vanilla; 1415,2612 = the current swapped model.
  // The opaque sword draw is never touched (this only fires on additive draws), so the blade stays visible.
  // A different sword model needs its own: `glow scan`->`glow show`->`glow sword add <sig>`.
  var glowSwordSet = { '1415,2612': 1, '244,205': 1, '63,37': 1 };
  var glowSwingSet = { 'dp,*': 1 };
  var glowAlpha = 0, glowDest = 0, glowSrc = 0;
  var glowHist = {}, glowBase = {};            // scan: sig -> count, and the idle baseline set
  var glowTex = null, glowSwordTexPtr = null;  // stage-0 texture, and the one the OPAQUE sword uses
  var glowSetRS = null, glowSetTSS = null, glowInternalRS = false;  // SetRenderState / SetTextureStageState + guard
  function glowAdditive() { return glowAlpha && glowDest === 2; }   // dest = D3DBLEND_ONE => additive
  function glowActive() { return glowScan || glowAllHide || glowSwordHide || glowSwingHide; }
  function glowHidden(sig, wild) {
    if (glowAllHide) return true;
    if (glowSwingHide && (glowSwingSet[sig] || glowSwingSet[wild])) return true;
    return false;
  }
  var mpSeenAny = 0, mpErrLogged = false;
  function mpGetLevelDesc(texPtr) {
    // NOTE: no explicit 'thiscall' — matches the working D3D9-vtable pattern already used in this file
    // (S.getBB/S.getRT below never specify an abi); an earlier version of this probe used 'thiscall'
    // explicitly here, which is the likely reason the very first live run reported zero hits.
    try {
      var vt = texPtr.readPointer();
      var fn = new NativeFunction(vt.add(17 * PS).readPointer(), 'int', ['pointer', 'uint', 'pointer']);
      var buf = Memory.alloc(32);
      var hr = fn(texPtr, 0, buf);
      if (hr !== 0) { if (!mpErrLogged) { mpErrLogged = true; log('matprobe: GetLevelDesc hr=' + hr + ' (0x' + (hr >>> 0).toString(16) + ')'); } return null; }
      var dims = [buf.add(24).readU32(), buf.add(28).readU32()];
      if (mpActive && mpSeenAny < 12) { mpSeenAny++; log('matprobe: saw stage0 texture ' + texPtr + ' dims=' + dims.join('x')); }
      return dims;
    } catch (e) { if (!mpErrLogged) { mpErrLogged = true; log('matprobe: GetLevelDesc threw ' + e); } return null; }
  }
  function mpClassify(w, h) {
    for (var cls in MP_DIM_SETS) { var ds = MP_DIM_SETS[cls];
      for (var i = 0; i < ds.length; i++) if (ds[i][0] === w && ds[i][1] === h) return cls; }
    return null;
  }
  // Which chunk's material-select code do we want the caller address of? Hiro's own sword (244,205,
  // confirmed = chunk 307) and the mesh it shares its GPU texture with (299,271, presumed enemy sword) —
  // if both signatures' SetTexture calls come from the SAME return address, material selection is
  // generic/data-driven per-entity (fix targets Hiro's specific entity/chunk data); if DIFFERENT, there
  // may be dedicated per-character code paths (a more direct file target).
  var MP_WATCH = { '244,205': 'hiro_sword', '299,271': 'shared_tex_partner', '38,44': 'hiro_sword_part2' };
  var mpSeenCallsites = {}, mpCallsiteBudget = 12;
  // 0x48f160 = the generic "bind this texture" wrapper (has its own per-stage render-state cache at a
  // fixed global 0x8fb344; the ACTUAL SetTexture call we hooked below always returns into it — proven by
  // Live Test 3, all three watched signatures returned to the SAME address, meaning it's mesh-agnostic).
  // It takes (renderCtxPtr, stage, texPtr); renderCtxPtr is per-caller, so THAT pointer — and whoever
  // calls this wrapper (0x48f160 has NO static callers -> virtual dispatch, same as the arrow-fire case)
  // — is the next place the per-mesh material decision actually lives.
  var MP_WRAP_VA = 0x48f160;
  var mpLastWrap = null, mpWrapSeen = {}, mpWrapBudget = 12;
  /* ---------- light: read/override the character shader's NAMED light constants ----------
     The shaders embed a CTAB (D3DXSHADER_CONSTANTTABLE) listing every constant's original HLSL
     name and register. That matters because the SAME register means different things in different
     shader variants — c192 is `v4BonesLights` in one skinned-character shader but
     `m44ModelViewProj` in another, and writing it blind corrupts the transform (stretched geometry)
     on the variant it doesn't belong to. So everything here is keyed by NAME, resolved per-shader
     from that shader's own table, and a write is clamped to the named constant's own span. */
  var ltShaders = {};      // vsHandle -> { name: {reg, count} }   (skinned characters only)
  var ltAllVS = {};        // vsHandle -> table for EVERY vertex shader, terrain and props included.
                           // Character-only capture is why "Surface reflect" never fired: terrain
                           // shaders declare vReflectionLevel but were never recorded.
  var ltPShaders = {};     // psHandle -> { name: {reg, count} }   (lighting often lives HERE)
  var ltCurVS = '0', ltCurPS = '0', ltLastDrawnPS = null;
  // The engine does NOT re-upload these constants every frame -- it caches them -- so simply
  // ceasing to write an override leaves OUR value in the register and the change appears permanent
  // ("light off does nothing"). Originals are captured before the first write and played back for a
  // few hundred draws on `off` so the game's own value wins again.
  // Constant registers are GLOBAL device state: c192 is v4BonesLights in one variant and
  // m44ModelViewProj in another. Reading them from the console returns whatever the LAST object
  // drawn left there (a world matrix, typically) -- not what this shader sees. So a dump request is
  // queued and serviced INSIDE the draw call of a shader that actually declares the name.
  var ltSnapWant = null;  // name the user asked to sample
  var ltProbe = 0, ltProbed = {};   // `light probe`: sweep every lighting-ish constant at draw time
  var ltProbeFilter = null;               // only report shaders declaring a constant matching this
  // `shading probe cull`: measure how far the FURTHEST drawn scatter object actually is. If that
  // number stays put while ScatterFadeFarStart is raised, the disappearance is a CPU-side cull and
  // no shader constant can move it -- which is the question three failed attempts have hinged on.
  var ltCullN = 0, ltCullMax = 0, ltCullCount = 0;
  var ltProbeWorld = 0, ltProbedW = {};   // `shading probe world`: same, for NON-character shaders --
                                          // stand at a campfire and it reports what the fire uses

  /* ---------- shading: live sliders in the overlay ----------
     The overlay is text-only (ID3DXFont), so each slider is a character bar that the mouse can
     click/drag. Values feed the SAME per-shader override path as the `light` command, so a name is
     only ever written into a shader whose own CTAB declares it.
     Defaults below are the values sampled AT the draw in Winter Range: specular exponent 100 is a
     razor-tight highlight, which on low-poly characters snaps facet to facet -- that is the
     "pixelated / polygon shaped reflection". Lowering it broadens the highlight into a smooth
     per-pixel gradient. */
  var plOpen = false, plDrag = -1;
  // Scope: these shaders are shared by every skinned character, so this restyles enemies and NPCs
  // as well as the player -- which is the intended look. `shading only` narrows it to the player: `v4EyePosObject` is the camera position in OBJECT space, so its
  // LENGTH is the camera-to-object distance, and in third person the nearest character is the
  // player. That is a heuristic, not an identity test.
  var plPlayerOnly = false, plMinDist = 1e9, plPrevMin = 1e9;
  // Presets live in globalUserSaveFile (shared with the launcher's SHADERS tab) via the existing
  // dc_save channel. Select-one: plActive names the applied preset, null = the level's own values.
  // Selection is three-way: null = Default (the level's own lighting), PL_NONE = edited away from
  // Default so nothing is selected, or a preset name. "Unsaved" is DERIVED by comparing against the
  // baseline rather than latched on edit, so dragging a value back to where it started clears it.
  var PL_NONE = { none: true };
  var plPresets = {}, plActive = null, plScroll = 0;
  var plEntry = null, plEntryText = '';    // 'new' | 'rename' while the name field is open
  var plActs = [];                         // hit boxes for the clickable action words
  // Scale params multiply what the game put in the register. Because the write is NOT undone after
  // the draw, a naive re-read next frame would see our own scaled value and scale it again, blowing
  // up exponentially. So remember what we last wrote per register: if the register still holds it,
  // the game hasn't touched it and we scale the ORIGINAL base again; if it differs, the game wrote
  // a fresh value (e.g. the next light's colour) and that becomes the new base.
  var ltScaleSeen = {};    // reg -> { wrote: [4], base: [4] }
  var ltWrites = 0, ltWritesShown = 0, ltHitShaders = 0;   // live diagnostics for the panel footer
  var ltWriteBy = {}, ltWriteByShown = {};   // per-constant write counts, so a dead slider is obvious
  var ltMissBy = {};                         // names that resolved on NO drawn shader
  var ltBaseBy = {}, ltBaseByShown = {};     // last base value a SCALE param multiplied. If this is
                                             // 0 the slider is mathematically inert (0 x anything
                                             // is 0) -- exactly why v4BonesLights did nothing.
  var PL_ROWS = 6;                       // visible rows in the scrollable preset list
  var PL_PARAMS = [
    { name: 'v4SpecularPower', label: 'Specular spread', min: 1, max: 100, def: 100, all4: true,
      hint: 'pow() exponent - lower = broader' },
    { name: 'vSpecularLevel',  label: 'Specular level',  min: 0, max: 4,   def: 2,   all4: false,
      hint: 'highlight brightness' },
    { name: 'fRimLightPower',  label: 'Rim spread',      min: 1, max: 32,  def: 16,  all4: false,
      hint: 'rim pow() exponent' },
    { name: 'fRimLightStrength', label: 'Rim strength',  min: 0, max: 4,   def: 1,   all4: false,
      hint: 'edge light intensity' },
    // Kept (the author's pick of the two duplicates). Its disassembly is
    //     mul oD0.xyz, r4, c216.x   /   mul oD1, r1, c216.x
    // so it scales the shader's FINAL output colour -- despite the name it is a character
    // BRIGHTNESS multiplier, not a self-shadow control. The entity v4LightColor slider fed the same
    // chain from upstream and looked identical in game, so that one was removed instead.
    { name: 'g_vBoneShadowMultiplier', label: 'Self-shadow', min: 0, max: 2, def: 1, all4: false,
      hint: 'character brightness / shading depth' },
    // SCALE mode: these multiply whatever the game already put in the register instead of replacing
    // it. v4LightColor is written per light pass, so an absolute value would flatten every lamp to
    // one colour; scaling keeps each light's own hue and only changes how strong it is.

    { name: 'v4SpecularColor', label: 'Entity reflect', min: 0, max: 3, def: 1, scale: true, rgb: true,
      hint: 'how strongly characters reflect' },
    // Verified against the bytecode, not inferred from the name:
    //   vReflectionLevel  -> `mad r3.xyz, r3, c7.x, r2` in ONE shader out of 241, and that shader
    //                        also declares samplerEnvironment + samplerRefraction2D + vBumpScale,
    //                        i.e. it is the WATER material. There is no world-wide reflection knob.
    //   v4LightMapColor   -> `lrp r1.xyz, r3.w, v6, c2` on world shaders: the lightmap endpoint of
    //                        the blend, so scaling it is effectively world light intensity.
    { name: 'vReflectionLevel', label: 'Water reflect', min: 0, max: 3, def: 1, scale: true, world: true,
      hint: 'reflections on water only' },
    // v4LightMapColor was tried here first and is INERT: it sits at 0 in these levels, and 0 x
    // anything is still 0 (351 writes, no visible change). v4DiffuseColor is the working lever --
    // the disassembly shows it as a straight multiply on world colour
    //   mul r2.xyz, v2.yzww, c0   /   mad r0.xyz, v4, c0, r2   /   mul r0.xyz, r0, c7
    // and it sits at 1.0, so scaling it moves.
    { name: 'v4DiffuseColor', label: 'World light', min: 0, max: 3, def: 1, scale: true, rgb: true, world: true,
      hint: 'terrain / prop brightness' },
    // Self-illuminated materials: `mul oD0.xyz, v1, c4` straight to the output colour, on 7 shaders
    // that declare NO lighting constants at all (only eye pos / opacity / fog) -- geometry that
    // emits rather than receives light.
    // WHICH objects use it CANNOT be read from the shader -- a shader states its maths, never which
    // meshes are drawn with it. Two guesses at that were wrong ("fire and lamps", then "glowing
    // plants"); observed in game it is the SWORD and its SHEATH in Winter Range, and one flower
    // type in C01. Naming it by mechanism (Emissive) is the only honest label. Fire and lamp flames
    // are particle emitters on a separate shader path and are unaffected.
    // v4LightColor on NON-SKINNED shaders (`mov r1, c21`, with v4LightPosObject/v4LightAttributes).
    // NOTE the scope split here is "declares v4Bones" vs not, i.e. SKINNED vs RIGID -- not character
    // vs world. Weapons are rigid attachments with no bones, so they land on this side. Observed in
    // game it moves WEAPONS only: terrain is lightmapped (static), so a dynamic light colour never
    // reaches it, and the campfire flame is a particle effect on another path entirely.
    // Glow geometry (windows, lamps). From Glow20.fx:
    //   OUT.Diffuse.rgb = v4Diffuse.rgb * v4DiffuseColor.rgb
    //   OUT.Diffuse.a   = v4Diffuse.a * v4Opacity.a * AlphaFade()
    //   OUT.col.rgb     = PremultiplyAlpha(OUT.col.rgb, IN.Diffuse.a)
    // so scaling v4DiffuseColor scales glow brightness directly. Gated on vTweenFactor, which the
    // glow shaders declare and world/foliage shaders do not.
    // NOTE this cannot touch fire/smoke: those are Sprite.fx/Trail.fx, whose brightness is
    // vertex colour x texture x a compiled-in literal, with no uniform anywhere in the path.
    // Fog, straight from the .fx:
    //     vFogOut = -fDistance * vFogSettings.y + vFogSettings.x     (one mad)
    // so .y is the density (1/(end-start)) and .x the offset. Scaling .y toward 0 pushes the fog
    // out to infinity = no fog; above 1 thickens it. `any: true` because vFogSettings appears on
    // world AND character shaders alike, and the base-is-0 guard means levels with fog disabled
    // (.y already 0) simply report that instead of pretending to work.
    // Reproduces the "wet / liquid" look that a broken reskin used to cause, on purpose: it binds a
    // flat grey texture over samplerSpecularMask so the whole character reads as shiny. Not a shader
    // constant -- the mask is a TEXTURE, which is why no constant could ever produce this.
    { name: 'ALPHAREF_GLOSS', label: 'Wet look', min: 0, max: 255, def: 0, glossMask: true,
      hint: 'gloss over the whole character' },
    { name: 'vFogSettings', label: 'Entity fog', min: 0, max: 3, def: 1, scale: true, yOnly: true, any: true,
      hint: 'fog on characters only' },
    { key: 'glowStrength', name: 'v4DiffuseColor', label: 'Glow strength', min: 0, max: 4, def: 1,
      scale: true, rgb: true, world: true, requires: 'vTweenFactor',
      hint: 'window / lamp glow (not fire)' },
    { key: 'lightWorld', name: 'v4LightColor', label: 'Weapon lights', min: 0, max: 4, def: 1, scale: true, rgb: true, world: true,
      hint: 'dynamic light on weapons / rigid props' },
    // `mul oT1.w, v1.w, c6.w` -- v4Opacity's .w scales vertex ALPHA, colour untouched. I guessed
    // this would brighten additive particles; observed in game it does something else entirely and
    // more useful: it is the ALPHA-TEST / blend term for vegetation and terrain. Turning it DOWN
    // makes foliage translucent then vanish (fruit cuts out below 1.0); turning it UP thickens
    // foliage; it also shifts terrain texture blending. Fire is unaffected -- flames are particles
    // whose colour is generated per-vertex on the CPU, with no shader constant at all.
    { name: 'v4Opacity', label: 'Foliage alpha', min: 0, max: 3, def: 1, scale: true, wOnly: true, world: true,
      hint: 'foliage density; also terrain blend' },
    { name: 'v4IlluminationColor', label: 'Emissive', min: 0, max: 4, def: 1, scale: true, rgb: true, world: true,
      hint: 'sword + sheath here; differs per level' }
  ];
  // Two sliders can target the same constant at different scopes (v4LightColor entity vs world),
  // so plVal and ltOverride are keyed by the slider's own key, never by the constant name.
  function plKey(pp) { return pp.key || pp.name; }
  var plVal = {};
  function plReset() { for (var i = 0; i < PL_PARAMS.length; i++) plVal[plKey(PL_PARAMS[i])] = PL_PARAMS[i].def; }
  plReset();

  // Push current slider values into the override table the draw hook already honours.
  function plApply() {
    // PL_NONE means "edited away from Default": the slider values still apply, nothing is selected.
    for (var i = 0; i < PL_PARAMS.length; i++) {
      var pp = PL_PARAMS[i], k = plKey(pp), v = plVal[k];
      if (pp.glossMask) {                      // texture bind, not a shader constant
        ltGloss = (!plOpen || v <= 0) ? 0 : Math.round(v);
        continue;
      }
      if (!plOpen || Math.abs(v - pp.def) < 1e-6) { delete ltOverride[k]; continue; }
      ltOverride[k] = pp.scale
        ? { name: pp.name, slot: 0, v: [v, v, v, v], scale: true, rgb: !!pp.rgb, wOnly: !!pp.wOnly,
            yOnly: !!pp.yOnly, any: !!pp.any, world: !!pp.world, requires: pp.requires }
        : { name: pp.name, slot: 0, v: pp.all4 ? [v, v, v, v] : [v, 0, 0, 0],
            world: !!pp.world, requires: pp.requires };
    }
    if (!plOpen) {                       // restore the game's own values on close
      for (var ok in ltOrig) { ltRestore[ok] = { v: ltOrig[ok], frames: 600 }; delete ltOrig[ok]; }
      ltScaleSeen = {};
    }
  }

  function plOnPreset() { return typeof plActive === 'string'; }
  function plBaseline() {
    var pr = plOnPreset() ? plPresets[plActive] : null, b = {};
    for (var i = 0; i < PL_PARAMS.length; i++) {
      var pp = PL_PARAMS[i];
      b[plKey(pp)] = (pr && pr[plKey(pp)] !== undefined) ? pr[plKey(pp)] : pp.def;
    }
    return b;
  }
  function plDirty() {
    var b = plBaseline();
    for (var i = 0; i < PL_PARAMS.length; i++) {
      if (Math.abs(plVal[plKey(PL_PARAMS[i])] - b[plKey(PL_PARAMS[i])]) > 1e-6) return true;
    }
    return false;
  }
  function plMeta(v) {
    var sp = v['v4SpecularPower'], rm = v['fRimLightPower'];
    return 'spec ' + (sp === undefined ? '-' : sp.toFixed(0))
         + '  rim ' + (rm === undefined ? '-' : rm.toFixed(0));
  }

  // Credit, pushed in from the launcher alongside the presets themselves (the console only ever
  // holds slider values). plAuthors: name -> {author, modified_by}; plMe is the name in Settings.
  var plAuthors = {}, plMe = '';
  function plCredit(nm) {
    var a = plAuthors[nm];
    if (!a || (!a.author && !a.modified_by)) return '';
    var who = function (n) { return (n && n === plMe) ? 'you' : n; };
    if (a.modified_by && a.modified_by !== a.author) {
      return 'by ' + who(a.author || '?') + ' · ed. ' + who(a.modified_by);
    }
    return 'by ' + who(a.author);
  }
  // Renaming someone else's preset would relabel their work, so it's blocked. A preset with no
  // recorded author (made before credits existed) still counts as yours. Copying it to a NEW name is
  // always allowed — that creates your own preset and leaves theirs untouched.
  function plMine(nm) {
    var a = plAuthors[nm];
    if (!a || !a.author) return true;
    return a.author === plMe;
  }

  function plPresetNames() { var a = []; for (var k in plPresets) a.push(k); a.sort(); return a; }

  function plSavePresets() {
    send({ type: 'dc_save', key: 'entity_presets', value: plPresets });
    send({ type: 'dc_save', key: 'entity_preset_active', value: plActive });
  }

  // Remembered separately from the presets: shading can be ON with no preset selected (the sliders
  // sitting at custom values), so the on/off state is its own key rather than implied by `active`.
  function plSaveOpen() { send({ type: 'dc_save', key: 'shading_on', value: plOpen }); }

  function plApplyPreset(nm) {
    if (nm === null || nm === PL_NONE) { plActive = null; plReset(); plApply(); return; }
    var pr = plPresets[nm]; if (!pr) return;
    plActive = nm;
    for (var i = 0; i < PL_PARAMS.length; i++) {
      var pp = PL_PARAMS[i];
      plVal[plKey(pp)] = (pr[plKey(pp)] === undefined) ? pp.def : pr[plKey(pp)];
    }
    plApply();
  }

  function plSaveCurrent(nm) {
    var o = {};
    for (var i = 0; i < PL_PARAMS.length; i++) o[PL_PARAMS[i].name] = plVal[PL_PARAMS[i].name];
    plPresets[nm] = o; plActive = nm;
    plAuthors[nm] = { author: plMe, modified_by: '' };
    plSavePresets();
  }

  // The launcher pushes the stored presets in at startup (and after edits in the SHADERS tab).
  // Restored at startup from globalUserSaveFile: the offset we found last time, and whether the
  // readout was left on. The offset is per-build, so it survives level loads and restarts.
  rpc.exports.dcSetPlayerPos = function (obj) {
    if (obj && typeof obj.off === 'number' && obj.off > 0) POS_OFF = obj.off | 0;
    if (obj && obj.on) posOverlay = 1;
    if (obj && obj.marks && typeof obj.marks === 'object') posMarks = obj.marks;
    if (obj && typeof obj.via === 'number') POS_VIA = obj.via;
    if (obj && typeof obj.slot === 'number') ZGEOM_SETPOS_SLOT = obj.slot;
    return { ok: true, off: POS_OFF, on: posOverlay };
  };

  rpc.exports.dcSetEntityPresets = function (obj) {
    plPresets = (obj && obj.presets) || {};
    plAuthors = (obj && obj.authors) || {};
    plMe = (obj && obj.me) || '';
    var act = (obj && obj.active) || null;
    // Restore the remembered on/off first; a selected preset can still force it on over the top.
    if (obj && typeof obj.open === 'boolean') plOpen = obj.open;
    if (act && plPresets[act]) { plOpen = true; plApplyPreset(act); }
    else { plActive = null; if (plOpen) plApply(); }
    return { ok: true, count: plPresetNames().length, active: plActive, open: plOpen };
  };

  var PL_X = 60, PL_BAR = 60 + 150;      // panel geometry (pixels); PL_BAR = slider bar column
  // Vertical layout is a chain: sliders -> rule -> PRESETS header -> (name field) -> list -> footer.
  // Each step is derived from the one above so nothing can land on top of anything else. The first
  // build hard-coded these and the header, the actions and row 0 all collided within ~6px.
  function plRowY(i) { return 100 + i * 22; }
  function plRuleY()  { return plRowY(PL_PARAMS.length) + 10; }
  function plHdrY()   { return plRuleY() + 24; }
  function plEntryY() { return plHdrY() + 24; }
  function plListTop(){ return plHdrY() + (plEntry ? 50 : 26); }

  // Rolled once per frame from the overlay, NOT from plDraw -- plDraw returns early when the
  // shading panel is closed, which left the quality panel's rows reading "not on any drawn shader"
  // while writes were in fact happening.
  function ltRollCounters() {
    ltWritesShown = ltWrites; ltWrites = 0; ltHitShaders = 0;
    ltWriteByShown = ltWriteBy; ltWriteBy = {}; ltMissBy = {};
    ltBaseByShown = ltBaseBy; ltBaseBy = {};
  }

  function plDraw() {
    plPrevMin = plMinDist; plMinDist = 1e9;      // roll the nearest-character distance per frame
    if (!plOpen) return;
    var dirty = plDirty();

    // Title + scope on one line, positioned by cursor: the fixed x used before let the trailing
    // rule dashes run underneath "[all entities]".
    var title = '── SHADING ';
    for (var t0 = 0; t0 < 30; t0++) title += '─';
    text(title, PL_X, 58, 0xFFFFE08A);
    text('[' + (plPlayerOnly ? 'player only' : 'all entities') + ']',
         PL_X + (title.length + 2) * S.charW, 58, 0xFF6A6A6E);
    text('drag a bar to adjust · green = changed from the level own value', PL_X, 76, 0xFF6A6A6E);

    for (var i = 0; i < PL_PARAMS.length; i++) {
      var pp = PL_PARAMS[i], k = plKey(pp), v = plVal[k], y = plRowY(i);
      var frac = (v - pp.min) / (pp.max - pp.min);
      var cells = 20, filled = Math.max(0, Math.min(cells, Math.round(frac * cells)));
      var barTxt = '';
      for (var c = 0; c < cells; c++) barTxt += (c < filled ? '#' : '-');
      var changed = Math.abs(v - pp.def) > 1e-6;
      text(pp.label, PL_X, y, changed ? 0xFF9AE68A : 0xFFBFC4C9);
      text('[' + barTxt + ']', PL_BAR, y, changed ? 0xFF9AE68A : 0xFF8A9096);
      text(v.toFixed(2), PL_BAR + (cells + 3) * S.charW, y, 0xFFE8E8E8);
      // When a slider is off its default, show whether it is actually reaching a shader this frame.
      if (pp.glossMask) {
        var gmsg = 'char draws ' + ltGlossSeen + ' · bound ' + ltGlossHits
                 + (ltGlossNoSampler ? ' · no mask sampler on ' + ltGlossNoSampler : '')
                 + (ltGlossErr ? ' · ' + ltGlossErr.slice(0, 70) : '');
        text(changed ? gmsg : pp.hint, PL_BAR + (cells + 11) * S.charW, y,
             changed ? (ltGlossHits > 0 ? 0xFF9AE68A : 0xFFD98A80) : 0xFF6A6A6E);
        ltGlossSeen = 0; ltGlossHits = 0; ltGlossNoSampler = 0;   // (ltGlossErr kept)
        continue;
      }
      if (changed) {
        var wn = ltWriteByShown[k] || 0;
        var msg, mcol;
        if (wn === 0) { msg = 'not on any drawn shader'; mcol = 0xFFD98A80; }
        else if (pp.scale) {
          var bs = ltBaseByShown[k];
          var mag = bs ? (pp.wOnly ? Math.abs(bs[3])
                        : pp.yOnly ? Math.abs(bs[1])
                        : Math.max(Math.abs(bs[0]), Math.abs(bs[1]), Math.abs(bs[2]))) : 0;
          if (bs && mag < 0.001) { msg = '→ ' + wn + '  base is 0 - nothing to scale'; mcol = 0xFFD98A80; }
          else { msg = '→ ' + wn + (bs ? ('  base ' + (pp.wOnly ? bs[3] : pp.yOnly ? bs[1] : bs[0]).toFixed(3)) : ''); mcol = 0xFF9AE68A; }
        } else { msg = '→ ' + wn; mcol = 0xFF9AE68A; }
        text(msg, PL_BAR + (cells + 11) * S.charW, y, mcol);
      } else {
        text(pp.hint, PL_BAR + (cells + 11) * S.charW, y, 0xFF6A6A6E);
      }
    }

    var ry = plRuleY();
    var rule = '';
    for (var d = 0; d < 46; d++) rule += '─';
    text(rule, PL_X, ry, 0xFF6A6A6E);

    // PRESETS header laid out left to right with a running cursor, so the flag, the active preset
    // name and the action words can never sit on top of each other whatever their lengths.
    var hy = plHdrY(), hx = PL_X;
    text('PRESETS', hx, hy, 0xFFFFE08A);
    hx += 9 * S.charW;
    if (dirty) {
      // Default has nothing stored to differ FROM, so it reads "unsaved"; a preset reads
      // "unsaved changes".
      var flagTxt = plOnPreset() ? 'unsaved changes' : 'unsaved';
      text(flagTxt, hx, hy, 0xFFE8C46A);
      hx += (flagTxt.length + 2) * S.charW;
    }
    if (plOnPreset()) {
      text(plActive, hx, hy, 0xFF9AE68A);
      hx += (plActive.length + 2) * S.charW;
    }
    plActs = [];
    var ax = Math.max(hx, PL_X + 300);
    var acts = [
      { id: 'new',    label: '+ new',  on: true },
      { id: 'save',   label: 'save',   on: plOnPreset() && dirty },
      { id: 'rename', label: 'rename', on: plOnPreset() && plMine(plActive) },
      { id: 'delete', label: 'delete', on: plOnPreset() }
    ];
    for (var a = 0; a < acts.length; a++) {
      var w = acts[a].label.length * S.charW;
      var col = !acts[a].on ? 0xFF4A4A4E : (acts[a].id === 'delete' ? 0xFFD98A80 : 0xFFBFC4C9);
      text(acts[a].label, ax, hy, col);
      if (acts[a].on) plActs.push({ id: acts[a].id, x0: ax - 4, x1: ax + w + 4, y0: hy - 4, y1: hy + 16 });
      ax += w + 3 * S.charW;
    }

    if (plEntry) {
      var ey = plEntryY();
      var lead = (plEntry === 'new' ? 'new preset: ' : 'rename to: ');
      text(lead + plEntryText + '_', PL_X, ey, 0xFFE8E8E8);
      text('enter = ok · esc = cancel',
           PL_X + (lead.length + 30) * S.charW, ey, 0xFF6A6A6E);
    }

    var ly = plListTop();
    var names = plPresetNames();
    var rows = [null].concat(names);
    if (plScroll > Math.max(0, rows.length - PL_ROWS)) plScroll = Math.max(0, rows.length - PL_ROWS);
    if (plScroll < 0) plScroll = 0;
    var META_X = PL_X + 26 * S.charW;          // fixed column, wide enough for a 24-char name
    var CRED_X = META_X + 20 * S.charW;        // credit gets its own column so the rows line up
    for (var r = 0; r < PL_ROWS && (r + plScroll) < rows.length; r++) {
      var idx = r + plScroll, nm = rows[idx], y2 = ly + r * 20;
      var sel = (nm === null) ? (plActive === null) : (plActive === nm);
      if (sel) text('*', PL_X, y2, 0xFF9AE68A);
      var label = (nm === null) ? 'Default' : nm;
      if (label.length > 24) label = label.slice(0, 23) + '…';
      text(label, PL_X + 2 * S.charW, y2, sel ? 0xFF9AE68A : 0xFFBFC4C9);
      text(nm === null ? 'the level own lighting' : plMeta(plPresets[nm]), META_X, y2, 0xFF6A6A6E);
      if (nm !== null) {
        var cr = plCredit(nm);
        if (cr) {
          if (cr.length > 26) cr = cr.slice(0, 25) + '…';
          // someone else's work reads slightly warmer, so it's obvious at a glance which are yours
          text(cr, CRED_X, y2, plMine(nm) ? 0xFF6A6A6E : 0xFF9A8C74);
        }
      }
    }
    var fy = ly + PL_ROWS * 20 + 6;
    // Diagnostics: how many character draws were seen last frame and how many constant writes
    // actually succeeded. If draws>0 but writes=0 the override table isn't matching the shader;
    // if writes>0 and nothing changes on screen, the constant isn't what drives the look.
    var ov = 0; for (var ok2 in ltOverride) ov++;
    text('draws ' + ltHitShaders + ' · overrides ' + ov + ' · writes ' + ltWritesShown,
         PL_X, fy + 18, (ltWritesShown > 0 ? 0xFF9AE68A : 0xFFD98A80));

    text(names.length + ' preset(s) · wheel over the list to scroll · click a row to apply'
         + (rows.length > PL_ROWS ? '  (' + (plScroll + 1) + '-'
            + Math.min(rows.length, plScroll + PL_ROWS) + ' of ' + rows.length + ')' : ''),
         PL_X, fy, 0xFF6A6A6E);
  }

  // Mouse -> sliders, action words and preset rows. Returns true when the panel claimed the click.
  function plMouse(down, dragging) {
    if (!plOpen) return false;
    var bx = PL_BAR, bw = 22 * S.charW;
    for (var i = 0; i < PL_PARAMS.length; i++) {
      var y = plRowY(i);
      if (S.vy >= y - 4 && S.vy <= y + 16 && S.vx >= bx - 6 && S.vx <= bx + bw + 6) {
        if (down || (dragging && plDrag === i)) {
          var pp = PL_PARAMS[i];
          var f = Math.max(0, Math.min(1, (S.vx - bx) / bw));
          plVal[plKey(pp)] = pp.min + f * (pp.max - pp.min);
          plDrag = i; plApply();
          if (plActive === null) plActive = PL_NONE;   // no longer "Default" once something moves
          return true;
        }
      }
    }
    if (down) {
      for (var a = 0; a < plActs.length; a++) {        // the clickable action words
        var h = plActs[a];
        if (S.vx >= h.x0 && S.vx <= h.x1 && S.vy >= h.y0 && S.vy <= h.y1) { plAction(h.id); return true; }
      }
      if (plInList()) {
        var rows = [null].concat(plPresetNames());
        var r = Math.floor((S.vy - plListTop() + 6) / 20) + plScroll;
        if (r >= 0 && r < rows.length) { plApplyPreset(rows[r]); plSavePresets(); return true; }
      }
    }
    return false;
  }

  function plAction(id) {
    if (id === 'new')    { plEntry = 'new';    plEntryText = ''; return; }
    if (id === 'rename') {
      if (!plOnPreset()) return;
      if (!plMine(plActive)) {                       // belt and braces: the word is greyed out too
        pushLine('"' + plActive + '" was made by ' + (plAuthors[plActive].author || 'someone else')
                 + ' - use "+ new" to save your own copy, or delete it');
        return;
      }
      plEntry = 'rename'; plEntryText = plActive; return;
    }
    if (id === 'save') {
      if (!plOnPreset()) return;
      var o = {};
      for (var i = 0; i < PL_PARAMS.length; i++) o[plKey(PL_PARAMS[i])] = plVal[plKey(PL_PARAMS[i])];
      plPresets[plActive] = o; plSavePresets();
      pushLine('saved "' + plActive + '"');
      return;
    }
    if (id === 'delete') {
      if (!plOnPreset()) return;
      var gone = plActive;
      delete plPresets[gone];
      plActive = null; plReset(); plApply(); plSavePresets();   // falls back to Default
      pushLine('deleted "' + gone + '"');
      return;
    }
  }

  // Name field keystrokes (routed here from the typing loop while plEntry is open).
  function plEntryKey(ch) {
    if (ch === '') { plEntryText = plEntryText.slice(0, -1); return; }
    if (plEntryText.length < 28) plEntryText += ch;
  }
  function plEntryCommit() {
    var nm = plEntryText.trim();
    if (!nm) { plEntry = null; return; }
    if (plEntry === 'new') {
      if (plPresets[nm]) { pushLine('a preset called "' + nm + '" already exists'); return; }
      var o = {};
      for (var i = 0; i < PL_PARAMS.length; i++) o[plKey(PL_PARAMS[i])] = plVal[plKey(PL_PARAMS[i])];
      plPresets[nm] = o; plActive = nm;
      plAuthors[nm] = { author: plMe, modified_by: '' };   // show the credit without a round-trip
    } else if (plEntry === 'rename' && plOnPreset()) {
      if (!plMine(plActive)) { pushLine('that preset is not yours to rename'); plEntry = null; return; }
      if (plPresets[nm]) { pushLine('a preset called "' + nm + '" already exists'); return; }
      plPresets[nm] = plPresets[plActive]; delete plPresets[plActive];
      plAuthors[nm] = plAuthors[plActive] || { author: plMe, modified_by: '' };
      delete plAuthors[plActive];
      plActive = nm;
    }
    plEntry = null; plEntryText = ''; plSavePresets(); plApply();
  }

  // Is the cursor over the preset list? (used for clicks and for wheel scrolling)
  function plInList() {
    if (!plOpen) return false;
    var top = plListTop() - 6, bot = top + PL_ROWS * 20 + 8;
    return S.vy >= top && S.vy <= bot && S.vx >= PL_X && S.vx <= PL_X + 300;
  }
  var ltOrig = {};        // name -> [4 floats] as they were before we touched them
  var ltRestore = {};     // name -> { v: [4 floats], frames: N }
  var ltOverride = {}, ltInstalled = false, ltSetVSC = null, ltGetVSC = null;
  var ltSetPSC = null, ltGetPSC = null, ltSetRS = null, ltGetRS = null;
  var ltSetTex = null, ltCreateTex = null;
  // "Wet look": Mod Studio reskins used to overwrite the SPECULAR MASK with the colour texture,
  // which made characters glossy all over. The mask is a texture (samplerSpecularMask), not a
  // constant -- so the same look is reproduced by binding a flat grey texture to that sampler.
  // The grey level IS the slider: 0 = untouched mask, 255 = shiny everywhere.
  var ltGloss = 0, ltGlossTex = null, ltGlossLevel = -1, ltGlossHits = 0;
  var ltGlossSeen = 0, ltGlossNoSampler = 0, ltGlossErr = '';
  // Grass may be thinning out through the ALPHA TEST rather than any distance value: distant blades
  // shrink, their texture mips average alpha down, and fragments fall under D3DRS_ALPHAREF and get
  // discarded. ScatterManual.fx/ScatterNew.fx both declare AlphaTestEnable/AlphaRef, and neither is
  // in the .MAT -- it is a render state, so it can only be seen and changed at the draw.
  var ltEffectDefs = {};      // psHandle -> [{reg, v[4]}] def constants of effect shaders
  var ltEffectBoost = 1.0, ltEffectHits = 0;
  // ⚠ Overriding the def REGISTER at draw time does nothing: 267419 writes/frame produced no visual
  // change, because the driver FOLDS `def` constants into the compiled microcode -- the shader never
  // reads c0 at all. The only way in is to rewrite the bytecode BEFORE CreatePixelShader, so the
  // driver compiles our value. Shaders are created at level load, so this applies on the next load.
  var ltFxPatch = 1.0, ltFxPatched = 0, ltFxKeep = [];
  // Identify the FIRE shader by a property fire actually has -- additive blending (DESTBLEND=ONE) --
  // rather than by guessing at constant signatures, which has now mislabelled grass and plants.
  var ltFxProbe = 0, ltFxSeen = {};
  var ltPsCode = {};      // psHandle -> raw bytecode, so a specific shader can be dumped out   // ltFxKeep: retain buffers (GC lifetime!)
  // World fog is NOT fixed-function: FOGSTART=150 / FOGEND=7500 were read and rewritten across
  // 472740 draws with zero visual change, because when a vertex shader outputs oFog D3D9 uses that
  // and ignores those states entirely. So world fog comes from vFogSettings too -- see the
  // shader+register keying fix for why the constant override was missing world shaders.
  var ltAlphaRef = -1, ltAlphaRefSeen = -1, ltAlphaTestSeen = -1;   // -1 = leave alone, -2 = disable test
  var LT_NAMES = ['v4BonesLights', 'v4LightColor', 'v4LightAttributes', 'v4LightPosObject',
                  'v4DiffuseColor', 'v4SpecularColor', 'v4LightBoundsObject',
                  'g_vBoneShadowMultiplier', 'v4Opacity'];

  // Particle/effect shaders (Sprite.fx, Trail.fx) hold their "overburn" multiplier as a `def`
  // constant baked into the bytecode -- e.g. `def c0, (2,0,0,0)` then `mov r0.xyz, c0.x`. Editing
  // the shipped .fx does NOTHING (the game loads precompiled bytecode; an x8 test showed no change),
  // but a `def` only SEEDS the register: SetPixelShaderConstantF on the same register overrides it
  // at runtime. That is the only way to reach fire/smoke brightness.
  // readByteArray of a fixed 16 KB throws when the shader sits near the end of a page, and the
  // catch made it look like the shader had no constants and no bytecode. Shrink until a read
  // succeeds -- this is why the particle shaders reported "(none)" and could never be dumped.
  function ltReadShader(pFunc) {
    var sizes = [16384, 8192, 4096, 2048, 1024, 512, 256, 128];
    for (var i = 0; i < sizes.length; i++) {
      try {
        var raw = pFunc.readByteArray(sizes[i]);
        if (raw) return raw;
      } catch (e) {}
    }
    return null;
  }

  function ltParseDefs(pFunc) {
    try {
      var raw = ltReadShader(pFunc); if (!raw) return null;
      var u = new Uint32Array(raw), f = new Float32Array(raw);
      var out = [];
      for (var i = 1; i < u.length - 5; i++) {
        if (u[i] === 0x0000FFFF) break;
        if ((u[i] & 0xFFFF) === 0x51) {                 // D3DSIO_DEF
          var reg = u[i+1] & 0x7FF;
          out.push({ reg: reg, v: [f[i+2], f[i+3], f[i+4], f[i+5]] });
        }
      }
      return out.length ? out : null;
    } catch (e) { return null; }
  }

  function ltParseCtab(pFunc) {
    try {
      var raw = ltReadShader(pFunc); if (!raw) return null;
      var u8 = new Uint8Array(raw), u32 = new Uint32Array(raw);
      var end = -1;
      for (var n = 0; n < u32.length; n++) if (u32[n] === 0x0000FFFF) { end = n; break; }
      if (end < 0) return null;
      // find 'CTAB' fourcc
      var base = -1;
      for (var i = 0; i < end * 4; i++)
        if (u8[i] === 0x43 && u8[i+1] === 0x54 && u8[i+2] === 0x41 && u8[i+3] === 0x42) { base = i + 4; break; }
      if (base < 0) return null;
      function u32at(o){ return u8[o] | (u8[o+1]<<8) | (u8[o+2]<<16) | (u8[o+3]<<24); }
      function u16at(o){ return u8[o] | (u8[o+1]<<8); }
      var count = u32at(base + 12), cinfo = u32at(base + 16);
      var out = {};
      for (var k = 0; k < count; k++) {
        var off = base + cinfo + k * 20;
        var nameOff = base + u32at(off), reg = u16at(off + 6), cnt = u16at(off + 8);
        var s = '';
        for (var p = nameOff; p < nameOff + 64 && u8[p]; p++) s += String.fromCharCode(u8[p]);
        out[s] = { reg: reg, count: cnt };
      }
      return out;
    } catch (e) { return null; }
  }

  function ltInstall(dev) {
    if (ltInstalled) return; ltInstalled = true;
    var vt = dev.readPointer();
    ltSetVSC = new NativeFunction(vt.add(94 * PS).readPointer(), 'int', ['pointer','uint','pointer','uint'], 'stdcall');
    ltGetVSC = new NativeFunction(vt.add(95 * PS).readPointer(), 'int', ['pointer','uint','pointer','uint'], 'stdcall');
    // Pixel-shader constants: Set=109, Get=110 (CreatePixelShader=106, SetPixelShader=107).
    ltSetRS = new NativeFunction(vt.add(57 * PS).readPointer(), 'int', ['pointer','uint','uint'], 'stdcall');
    ltSetTex = new NativeFunction(vt.add(65 * PS).readPointer(), 'int', ['pointer','uint','pointer'], 'stdcall');
    ltCreateTex = new NativeFunction(vt.add(23 * PS).readPointer(), 'int',
                    ['pointer','uint','uint','uint','uint','uint','uint','pointer','pointer'], 'stdcall');
    ltGetRS = new NativeFunction(vt.add(58 * PS).readPointer(), 'int', ['pointer','uint','pointer'], 'stdcall');
    ltSetPSC = new NativeFunction(vt.add(109 * PS).readPointer(), 'int', ['pointer','uint','pointer','uint'], 'stdcall');
    ltGetPSC = new NativeFunction(vt.add(110 * PS).readPointer(), 'int', ['pointer','uint','pointer','uint'], 'stdcall');
    Interceptor.attach(vt.add(106 * PS).readPointer(), {         // CreatePixelShader
      onEnter: function (a) {
        this.pf = a[1]; this.pp = a[2];
        if (ltFxPatch === 1.0) return;
        try {
          var defs = ltParseDefs(a[1]);     // may legitimately be null
          var tabc = ltParseCtab(a[1]);
          // ⚠ this used to require `defs` too, which rejected the emissive shader outright -- it has
          // NO def constants, which is the whole reason the shift modifier is needed for it.
          if (!tabc) return;
          var floats = 0;
          for (var dn in tabc) if (dn.indexOf('sampler') !== 0) floats++;
          if (floats !== 0) return;                    // not an effect shader
          // ⚠ "no float constants + a def" also matches the SCATTER (grass) shaders, and patching
          // those made all the grass glow. Particle shaders carry `def c0,(2,0,0,0)` -- the overburn
          // alone; grass carries `def c0,(1,2,0,0)` where .x=1 feeds an alpha lrp. So require a def
          // whose ONLY non-zero component is the overburn.
          // The emissive/fire shader (dumped live, ps_2_1) is:
          //     tex r0,t0,b0 / tex r1,t1,b1 / mul r0.xyz,r0,r1 / mul r0.xyz,r0,v0 / mov r0.w,c0.w
          // brightness = diffuse x illumination x vertex colour, with NO multiplier constant. So
          // there is nothing to scale -- but D3D9's destination SHIFT modifier (bits 24..27 of the
          // dest token) multiplies a result by 2/4/8 for free. Setting it on the colour mul is how
          // to brighten a shader that has no constants at all.
          var isEmissive = !!tabc['samplerIllumination'];
          if (!isEmissive) return;
          // copy the token stream, scale the overburn literals, hand the copy to the driver
          // ⚠ was a raw readByteArray(16384) here, which FAULTS for a shader near the end of a
          // page -- the same bug that made these shaders report no constants. The catch swallowed
          // it, so every small shader was silently skipped and `patched` stayed 0.
          var rawp = ltReadShader(a[1]); if (!rawp) return;
          var end = 0, u0 = new Uint32Array(rawp);
          for (var q = 0; q < u0.length; q++) { if (u0[q] === 0x0000FFFF) { end = (q + 1) * 4; break; } }
          if (!end) return;
          var buf = Memory.alloc(end);
          buf.writeByteArray(a[1].readByteArray(end));
          // shift codes: 1 = x2, 2 = x4, 3 = x8 (0xF = /2, 0xE = /4)
          var shift = 0;
          if (ltFxPatch >= 7.5) shift = 3;
          else if (ltFxPatch >= 3.5) shift = 2;
          else if (ltFxPatch >= 1.5) shift = 1;
          else if (ltFxPatch <= 0.3) shift = 0xE;
          else if (ltFxPatch <= 0.7) shift = 0xF;
          if (!shift) return;
          var u = new Uint32Array(buf.readByteArray(end));
          var lastMul = -1;
          for (var i = 1; i < u.length - 2; i++) {
            if (u[i] === 0x0000FFFF) break;
            var opc = u[i] & 0xFFFF;
            if (opc === 0xFFFE) { i += ((u[i] >> 16) & 0x7FFF); continue; }
            if (opc === 0x05) lastMul = i;             // D3DSIO_MUL -- remember the last one
            var ln0 = (u[i] >> 24) & 0xF;
            i += (ln0 ? ln0 : 1) - 1 + 1 - 1;          // step to the next instruction token
          }
          if (lastMul < 0) return;
          var dtokOff = (lastMul + 1) * 4;             // destination token follows the opcode
          var dtok = buf.add(dtokOff).readU32();
          buf.add(dtokOff).writeU32((dtok & ~(0xF << 24)) | (shift << 24));
          ltFxKeep.push(buf);                          // keep alive or Frida GCs it mid-use
          a[1] = buf; this.pf = buf; ltFxPatched++;
        } catch (e) {}
      },
      onLeave: function (r) {
        try {
          if (r.toInt32() !== 0) return;
          var tab = ltParseCtab(this.pf);
          var h2 = this.pp.readPointer().toString();
          if (tab) ltPShaders[h2] = tab;
          // Keep the bytecode of EVERY pixel shader. This used to live inside the `defs && tab`
          // branch below, so shaders with no def constants -- precisely the particle ones we are
          // hunting -- were never recorded and `shading dump` could not find them.
          try {
            var rawb = ltReadShader(this.pf);
            var uu = new Uint32Array(rawb), endb = 0;
            for (var qq = 0; qq < uu.length; qq++) { if (uu[qq] === 0x0000FFFF) { endb = (qq+1)*4; break; } }
            if (endb) ltPsCode[h2] = this.pf.readByteArray(endb);
          } catch (e) {}
          var defs = ltParseDefs(this.pf);
          // An effect shader is tiny: no float constants at all, just a sampler, plus a def
          // holding the overburn literal. That signature separates it from every other PS.
          if (defs && tab) {
            var floats = 0;
            for (var dn in tab) if (dn.indexOf('sampler') !== 0) floats++;
            ltEffectDefs[h2] = defs;   // record for all shaders; the probe reports them
          }
        } catch (e) {}
      }
    });
    Interceptor.attach(vt.add(107 * PS).readPointer(), { onEnter: function (a) { ltCurPS = a[1].toString(); } });
    Interceptor.attach(vt.add(91 * PS).readPointer(), {          // CreateVertexShader
      onEnter: function (a) { this.pf = a[1]; this.pp = a[2]; },
      onLeave: function (r) {
        try {
          if (r.toInt32() !== 0) return;
          var tab = ltParseCtab(this.pf);
          if (tab) {
            var h = this.pp.readPointer().toString();
            ltAllVS[h] = tab;
            if (tab['v4Bones']) ltShaders[h] = tab;      // skinned characters get the entity sliders
          }
        } catch (e) {}
      }
    });
    Interceptor.attach(vt.add(92 * PS).readPointer(), { onEnter: function (a) { ltCurVS = a[1].toString(); } });
    Interceptor.attach(vt.add(82 * PS).readPointer(), {          // DrawIndexedPrimitive
      // NOTE: an earlier version restored each constant in onLeave so a write could only affect the
      // one draw it was made for. In theory that is the correct, tidy thing to do -- D3D9 records
      // state per draw call. In practice it stopped every slider having any visible effect, so it
      // is gone. Values are left set; the game overwrites them on the next object that cares, and
      // affecting all entities is the wanted behaviour anyway. `light off` / closing the panel
      // still restores the originals through ltOrig/ltRestore.
      onEnter: function () {
        var tab = ltShaders[ltCurVS];
        var atab = ltAllVS[ltCurVS];
        // World-scope params (terrain, props, water) apply on ANY shader; entity params only on the
        // skinned-character ones.
        var anyWorld = false;
        for (var wk in ltOverride) if (ltOverride[wk].world) { anyWorld = true; break; }
        // Anything that needs to observe or touch a NON-character draw has to be listed here, or it
        // sits behind this early-out and silently never runs. That has now produced three false
        // negatives (cull counter, diagnostics roll, alpha-test sampling) -- add to this list when
        // adding any new per-draw consumer.
        var wantRS = (ltAlphaRef !== -1) || (ltAlphaRefSeen < 0);   // alpha-test sample/override
        var wantFX = (ltEffectBoost !== 1.0) || (ltFxProbe > 0) || (ltGloss > 0);
        // ⚠ FOURTH time a consumer was added without being listed here and silently never ran.
        // The effect override needs NO vertex-shader table (it works off the bound PIXEL shader),
        // so it must not be gated on `atab` either.
        if (!tab && !(anyWorld && atab) && !(ltProbeWorld > 0 && atab)
                 && !(ltCullN > 0 && atab) && !(wantRS && atab) && !wantFX) return;
        if (tab) { ltLastDrawn = ltCurVS; ltHitShaders++; }     // the shader really drawing a character
        ltLastDrawnPS = ltCurPS;                                // ...and its pixel shader
        var ptab = ltPShaders[ltCurPS];
        // Overrides are applied BEFORE the probe/cull blocks below: they used to run after,
        // so every probe reported the game's original value and could never show whether an
        // override had landed. That made `shading probe world scatter` look like proof the
        // write was failing when it may simply not have happened yet this frame.
        // `any` params (fog) live on BOTH character and world shaders, so try both tables. Using
        // only the `world` flag meant a param that sets neither scope searched the CHARACTER table
        // only -- which is why Fog density moved entities and left the world fog untouched.
        function ltLocate(nm, world, any) {
          if (any) {
            if (tab && tab[nm]) return { c: tab[nm], isPS: false };
            if (atab && atab[nm]) return { c: atab[nm], isPS: false };
            if (ptab && ptab[nm]) return { c: ptab[nm], isPS: true };
            return null;
          }
          var vt2 = world ? atab : tab;
          if (vt2 && vt2[nm]) return { c: vt2[nm], isPS: false };
          if (ptab && ptab[nm]) return { c: ptab[nm], isPS: true };
          return null;
        }
        if (ltFxProbe > 0 && ltGetRS && !ltFxSeen[ltCurPS]) {
          try {
            var sb = Memory.alloc(4), db = Memory.alloc(4), ab = Memory.alloc(4);
            ltGetRS(S.dev, 19, sb);           // D3DRS_SRCBLEND
            ltGetRS(S.dev, 20, db);           // D3DRS_DESTBLEND
            ltGetRS(S.dev, 27, ab);           // D3DRS_ALPHABLENDENABLE
            var sbv = sb.readU32(), dbv = db.readU32(), abv = ab.readU32();
            if (abv && dbv === 2) {           // D3DBLEND_ONE destination = additive
              ltFxSeen[ltCurPS] = 1; ltFxProbe--;
              var defs2 = ltEffectDefs[ltCurPS];
              var nm2 = [];
              var pt2 = ltPShaders[ltCurPS];
              if (pt2) for (var pk in pt2) nm2.push(pk);
              pushLine('ADDITIVE draw  PS ' + ltCurPS + '  src=' + sbv + ' dst=' + dbv);
              pushLine('   constants: ' + (nm2.join(' ') || '(none)'));
              if (defs2) {
                for (var d2 = 0; d2 < defs2.length; d2++) {
                  pushLine('   def c' + defs2[d2].reg + ' = ' + defs2[d2].v.map(function (x) { return x.toFixed(2); }).join(' '));
                }
              } else pushLine('   (no def constants recorded)');
            }
          } catch (e) {}
        }
        // Was gated on `tab` (skinned characters only), which is why it reached the ninjas and
        // nothing else. Any draw whose pixel shader declares samplerSpecularMask can take it --
        // enemies, props, scenery. Draws without that sampler are simply unreachable this way.
        if (ltGloss > 0) {
          ltGlossSeen++;
          if (!(ptab && ptab['samplerSpecularMask'])) ltGlossNoSampler++;
        }
        if (ltGloss > 0 && ptab && ptab['samplerSpecularMask'] && ltSetTex && ltCreateTex) {
          try {
            if (ltGlossLevel !== ltGloss) {            // (re)build only when the value changes
              ltGlossErr = 'stage:alloc';
              var pp2 = Memory.alloc(PS);
              ltGlossErr = 'stage:create';
              // 1x1 A8R8G8B8 (fmt 21) in D3DPOOL_MANAGED (1), created HERE on the render thread --
              // a cross-thread CreateTexture is undefined behaviour in a non-multithreaded device.
              if (ltCreateTex(S.dev, 1, 1, 1, 0, 21, 1, pp2, ptr(0)) === 0) {
                ltGlossErr = 'stage:vtbl';
                var t2 = pp2.readPointer();
                var lr = Memory.alloc(8);
                var lock = new NativeFunction(t2.readPointer().add(19 * PS).readPointer(),
                                              'int', ['pointer','uint','pointer','pointer','uint'], 'stdcall');
                var unlock = new NativeFunction(t2.readPointer().add(20 * PS).readPointer(),
                                                'int', ['pointer','uint'], 'stdcall');
                ltGlossErr = 'stage:lock';
                if (lock(t2, 0, lr, ptr(0), 0) === 0) {
                  var g = ltGloss & 0xFF;
                  // ⚠ `0xFF << 24` is NEGATIVE in JS -- bitwise ops yield a SIGNED 32-bit int, so
                  // writeU32 rejects it ("expected an unsigned integer"). `>>> 0` makes it unsigned.
                  lr.add(PS).readPointer().writeU32((((0xFF << 24) | (g << 16) | (g << 8) | g)) >>> 0);
                  unlock(t2, 0);
                  ltGlossTex = t2; ltGlossLevel = ltGloss; ltGlossErr = '';
                }
              }
            }
            if (ltGlossTex) {
              ltGlossErr = 'stage:settex reg=' + ptab['samplerSpecularMask'].reg;
              ltSetTex(S.dev, ptab['samplerSpecularMask'].reg >>> 0, ltGlossTex);
              ltGlossErr = '';
              ltGlossHits++;
            }
          } catch (e) { ltGlossErr = ltGlossErr + ' >> ' + e; }   // keep the stage label
        }
        if (ltEffectBoost !== 1.0 && ltSetPSC) {
          var edefs = ltEffectDefs[ltCurPS];
          if (edefs) {
            for (var ei = 0; ei < edefs.length; ei++) {
              try {
                var eb = Memory.alloc(16), dv = edefs[ei].v;
                // Scale ONLY the components that hold the overburn literal. Some effect shaders use
                // `def c0,(1,2,0,0)` where .x=1 feeds an lrp for alpha -- scaling that too would
                // change transparency, not brightness.
                for (var ec = 0; ec < 4; ec++) {
                  eb.add(ec*4).writeFloat(dv[ec] >= 1.5 ? dv[ec] * ltEffectBoost : dv[ec]);
                }
                ltSetPSC(S.dev, edefs[ei].reg, eb, 1);
                ltEffectHits++;
              } catch (e) {}
            }
          }
        }
        if (atab && atab['ScatterFadeNearStart'] && ltSetRS) {     // a scatter draw
          try {
            if (ltAlphaRefSeen < 0 && ltGetRS) {
              var rb = Memory.alloc(4);
              if (ltGetRS(S.dev, 24, rb) === 0) ltAlphaRefSeen = rb.readU32();   // D3DRS_ALPHAREF = 24
              var eb2 = Memory.alloc(4);
              if (ltGetRS(S.dev, 15, eb2) === 0) ltAlphaTestSeen = eb2.readU32(); // D3DRS_ALPHATESTENABLE
            }
            if (ltAlphaRef === -2) ltSetRS(S.dev, 15, 0);          // disable the test entirely
            else if (ltAlphaRef >= 0) ltSetRS(S.dev, 24, ltAlphaRef);
          } catch (e) {}
        }
        // player-only gate: measure this object's camera distance and skip anything clearly farther
        // than the nearest character seen last frame.
        var plSkip = false;
        if (plOpen && plPlayerOnly && tab['v4EyePosObject']) {
          try {
            var eb = Memory.alloc(16);
            if (ltGetVSC(S.dev, tab['v4EyePosObject'].reg, eb, 1) === 0) {
              var ex = eb.readFloat(), ey = eb.add(4).readFloat(), ez = eb.add(8).readFloat();
              var dist = Math.sqrt(ex*ex + ey*ey + ez*ez);
              if (dist < plMinDist) plMinDist = dist;
              if (dist > plPrevMin * 1.25 + 1) plSkip = true;   // not the closest character
            }
          } catch (e) {}
        }
        if (plSkip) return;
        for (var nm in ltOverride) {
          var o = ltOverride[nm];
          if (!o.any) {
            if (!o.world && !tab) continue;                      // entity param, not a character draw
            if (o.world && tab) continue;                        // world param, don't touch characters
          }
          // `requires` marks a shader FAMILY. v4DiffuseColor appears on world shaders AND on the
          // glow shaders, so the glow slider demands vTweenFactor -- present on Glow*.fx and only
          // 3 shaders overall -- to avoid also re-lighting terrain.
          if (o.requires) {
            var rt = atab || tab;
            if (!(rt && rt[o.requires]) && !(ptab && ptab[o.requires])) continue;
          }
          var loc = ltLocate(o.name || nm, o.world, o.any);
          if (!loc || o.slot >= loc.c.count) { ltMissBy[nm] = (ltMissBy[nm] || 0) + 1; continue; }
          var reg = loc.c.reg + o.slot;
          try {
            var okey = nm + '@' + o.slot;
            if (!(okey in ltOrig)) {                              // remember what the game had
              var rb = Memory.alloc(16);
              if ((loc.isPS ? ltGetPSC : ltGetVSC)(S.dev, reg, rb, 1) === 0) {
                ltOrig[okey] = [rb.readFloat(), rb.add(4).readFloat(),
                                rb.add(8).readFloat(), rb.add(12).readFloat()];
              }
            }
            // snapshot what this DRAW would have used, so onLeave can put it back exactly
            var cur = Memory.alloc(16), had = null;
            if ((loc.isPS ? ltGetPSC : ltGetVSC)(S.dev, reg, cur, 1) === 0) {
              had = [cur.readFloat(), cur.add(4).readFloat(), cur.add(8).readFloat(), cur.add(12).readFloat()];
            }
            var b = Memory.alloc(16);
            if (o.scale) {
              if (!had) had = ltOrig[okey];             // fall back to what the game first had
              if (!had) continue;                       // still nothing to scale against
              // ⚠ keyed by register ALONE this collides: the same register number means different
              // constants in different shaders (vFogSettings sits at a different register per
              // shader), so a world draw could reuse a character shader's cached base and end up
              // scaling the wrong number. Key by shader + register.
              var skey = (loc.isPS ? ltCurPS : ltCurVS) + ':' + reg;
              var seen = ltScaleSeen[skey], base = had;
              if (seen) {
                var same = true;
                for (var q = 0; q < 4; q++) if (Math.abs(seen.wrote[q] - had[q]) > 1e-5) { same = false; break; }
                if (same) base = seen.base;             // register still holds OUR value -> reuse the base
              }
              var f = o.v[0];
              var lastK = o.rgb ? 3 : 4;                // rgb-only keeps alpha untouched
              var out = [0,0,0,0];
              for (var k = 0; k < 4; k++) {
                out[k] = o.wOnly ? ((k === 3) ? base[k] * f : base[k])   // alpha-only
                     : o.yOnly ? ((k === 1) ? base[k] * f : base[k])       // density-only (fog)
                     : ((k < lastK) ? base[k] * f : base[k]);
                b.add(k*4).writeFloat(out[k]);
              }
              ltScaleSeen[skey] = { wrote: out, base: base };
              ltBaseBy[nm] = base;
            } else {
              for (var k = 0; k < 4; k++) b.add(k*4).writeFloat(o.v[k]);
            }
            if ((loc.isPS ? ltSetPSC : ltSetVSC)(S.dev, reg, b, 1) === 0) {
              ltWrites++; ltWriteBy[nm] = (ltWriteBy[nm] || 0) + 1;
            }
          } catch (e) {}
        }
        for (var rk in ltRestore) {                               // put the game's values back
          var r = ltRestore[rk];
          var rnm = rk.split('@')[0], rslot = parseInt(rk.split('@')[1], 10);
          var rloc = ltLocate(rnm, true);
          if (!rloc || rslot >= rloc.c.count) { delete ltRestore[rk]; continue; }
          try {
            var rb2 = Memory.alloc(16);
            for (var k2 = 0; k2 < 4; k2++) rb2.add(k2*4).writeFloat(r.v[k2]);
            (rloc.isPS ? ltSetPSC : ltSetVSC)(S.dev, rloc.c.reg + rslot, rb2, 1);
          } catch (e) {}
          if (--r.frames <= 0) delete ltRestore[rk];
        }
        if (ltCullN > 0 && atab && !tab && atab['ScatterFadeFarStart'] && atab['v4EyePosObject']) {
          try {
            var cb = Memory.alloc(16);
            if (ltGetVSC(S.dev, atab['v4EyePosObject'].reg, cb, 1) === 0) {
              var cx = cb.readFloat(), cy = cb.add(4).readFloat(), cz = cb.add(8).readFloat();
              var cd = Math.sqrt(cx*cx + cy*cy + cz*cz);
              if (cd > ltCullMax) ltCullMax = cd;
              ltCullCount++;
            }
          } catch (e) {}
        }
        if (ltProbeWorld > 0 && atab && !tab && !ltProbedW[ltCurVS]) {
          // With a filter, skip shaders that don't declare a matching constant -- this is how you
          // ask "which shader is actually drawing the grass?" instead of sampling the first 6 draws.
          var passes = true;
          if (ltProbeFilter) {
            passes = false;
            for (var fk in atab) if (fk.toLowerCase().indexOf(ltProbeFilter) >= 0) { passes = true; break; }
            if (!passes && ptab) for (var fp in ptab) if (fp.toLowerCase().indexOf(ltProbeFilter) >= 0) { passes = true; break; }
          }
          if (!passes) { ltProbedW[ltCurVS] = 1; }
          else {
          ltProbedW[ltCurVS] = 1; ltProbeWorld--;
          var names = [];
          for (var wn2 in atab) if (wn2.indexOf('m44') !== 0) names.push(wn2);
          pushLine('-- world VS ' + ltCurVS + ' --');
          for (var wi = 0; wi < names.length; wi++) {
            var wc = atab[names[wi]];
            try {
              var wbuf = Memory.alloc(16);
              if (ltGetVSC(S.dev, wc.reg, wbuf, 1) === 0) {
                pushLine('  ' + names[wi] + ' = ' + wbuf.readFloat().toFixed(3) + ' '
                  + wbuf.add(4).readFloat().toFixed(3) + ' ' + wbuf.add(8).readFloat().toFixed(3)
                  + ' ' + wbuf.add(12).readFloat().toFixed(3));
              }
            } catch (e) {}
          }
          if (ptab) {
            var pn2 = [];
            for (var qn2 in ptab) if (qn2.indexOf('sampler') !== 0) pn2.push(qn2);
            if (pn2.length) pushLine('   PS ' + ltCurPS + ':');
            for (var qi = 0; qi < pn2.length; qi++) {
              var qc2 = ptab[pn2[qi]];
              try {
                var qb2 = Memory.alloc(16);
                if (ltGetPSC(S.dev, qc2.reg, qb2, 1) === 0) {
                  pushLine('     ' + pn2[qi] + ' = ' + qb2.readFloat().toFixed(3) + ' '
                    + qb2.add(4).readFloat().toFixed(3) + ' ' + qb2.add(8).readFloat().toFixed(3)
                    + ' ' + qb2.add(12).readFloat().toFixed(3));
                }
              } catch (e) {}
            }
          }
          }
        }
        if (ltProbe > 0 && !ltProbed[ltCurVS]) {
          ltProbed[ltCurVS] = 1; ltProbe--;
          var RX = /Light|Rim|Bump|Spec|SubSurface|Illum|Lightmap|Ambient|Diffuse|Fog|Shadow/i;
          var any = false;
          for (var pn in tab) {
            if (pn === 'v4Bones' || !RX.test(pn)) continue;
            var pc = tab[pn];
            for (var pq = 0; pq < pc.count && pq < 4; pq++) {
              try {
                var pbuf = Memory.alloc(16);
                if (ltGetVSC(S.dev, pc.reg + pq, pbuf, 1) === 0) {
                  if (!any) { pushLine('-- VS ' + ltCurVS + ' --'); any = true; }
                  pushLine('  ' + pn + (pc.count > 1 ? '[' + pq + ']' : '') + ' = '
                    + pbuf.readFloat().toFixed(3) + ' ' + pbuf.add(4).readFloat().toFixed(3) + ' '
                    + pbuf.add(8).readFloat().toFixed(3) + ' ' + pbuf.add(12).readFloat().toFixed(3));
                }
              } catch (e) {}
            }
          }
          if (ptab) {
            var anyp = false;
            for (var qn in ptab) {
              if (qn.indexOf('sampler') === 0 || !RX.test(qn)) continue;
              var qc = ptab[qn];
              for (var qq = 0; qq < qc.count && qq < 4; qq++) {
                try {
                  var qbuf = Memory.alloc(16);
                  if (ltGetPSC(S.dev, qc.reg + qq, qbuf, 1) === 0) {
                    if (!anyp) { pushLine('-- PS ' + ltCurPS + ' --'); anyp = true; }
                    pushLine('  ' + qn + (qc.count > 1 ? '[' + qq + ']' : '') + ' = '
                      + qbuf.readFloat().toFixed(3) + ' ' + qbuf.add(4).readFloat().toFixed(3) + ' '
                      + qbuf.add(8).readFloat().toFixed(3) + ' ' + qbuf.add(12).readFloat().toFixed(3));
                  }
                } catch (e) {}
              }
            }
          }
        }
        if (ltSnapWant) {
          var want = ltSnapWant;
          var wl = tab[want] ? { c: tab[want], isPS: false }
                             : (ptab && ptab[want] ? { c: ptab[want], isPS: true } : null);
          if (wl) {
            ltSnapWant = null;                     // one-shot: sample this draw only
            pushLine(want + '  c' + wl.c.reg + '..c' + (wl.c.reg + wl.c.count - 1)
                     + '  (sampled AT the draw)');
            for (var sq = 0; sq < wl.c.count && sq < 16; sq++) {
              try {
                var sb = Memory.alloc(16);
                if ((wl.isPS ? ltGetPSC : ltGetVSC)(S.dev, wl.c.reg + sq, sb, 1) === 0) {
                  pushLine('   [' + sq + '] ' + sb.readFloat().toFixed(3) + ' ' + sb.add(4).readFloat().toFixed(3)
                         + ' ' + sb.add(8).readFloat().toFixed(3) + ' ' + sb.add(12).readFloat().toFixed(3));
                }
              } catch (e) {}
            }
          }
        }
      }
    });
  }

  // Which character shader was bound on the most recent character draw — that's the one actually
  // rendering the body, as opposed to whichever happens to enumerate first (often a shadow pass).
  var ltLastDrawn = null;

  // Every DISTINCT character-shader layout seen so far, collapsed by its set of constant names.
  // `light` alone only reports the last-drawn shader, which hid the fact that the engine uses
  // several variants -- the one drawing Hiro had no light uniforms at all, while others carry
  // v4BonesLights / v4LightAmbientColor. Engine uniform vocabulary (from the prototype PDB):
  // v4LightAmbientColor, v4BonesLights(11), v4LightAttributes1..3, v4LightPosObject1..3,
  // v4LightColor, v4LightMapColor, v4CharacterFlash, v4Opacity, g_vBoneShadowMultiplier.
  function ltShowAll() {
    var seen = {}, n = 0, shown = 0;
    function collect(tab, tag, handle) {
      if (!tab) return;
      var names = [];
      for (var nm in tab) if (nm !== 'v4Bones') names.push(nm);
      names.sort();
      var key = tag + '|' + names.join(',');
      if (seen[key]) { seen[key].count++; return; }
      seen[key] = { tag: tag, names: names, handle: handle, count: 1 };
    }
    for (var h in ltShaders) { n++; collect(ltShaders[h], 'VS', h); }
    for (var h2 in ltPShaders) { collect(ltPShaders[h2], 'PS', h2); }
    pushLine('character shaders seen: ' + n + '  distinct layouts:');
    for (var k in seen) {
      var e = seen[k];
      var lit = e.names.filter(function (x) { return /Light|Bones?Lights|Ambient/i.test(x); });
      pushLine('  [' + e.tag + ' x' + e.count + '] ' + (e.names.join(' ') || '(none)'));
      if (lit.length) pushLine('        ^ LIGHTING: ' + lit.join(' '));
      shown++;
      if (shown > 14) { pushLine('  ...'); break; }
    }
    pushLine('set one with:  light <name> <slot> <r> <g> <b> <a>');
  }

  function ltShow() {
    var n = 0; for (var k in ltShaders) n++;
    if (!n) { pushLine('light: no character shader seen yet — get a character on screen first'); return; }
    var handle = ltLastDrawn && ltShaders[ltLastDrawn] ? ltLastDrawn : null;
    if (!handle) for (var h in ltShaders) { handle = h; break; }
    pushLine('character shaders seen: ' + n + '   last-drawn VS ' + handle);
    ltDumpTable(ltShaders[handle], 'VS', ltGetVSC);
    var ph = ltLastDrawnPS && ltPShaders[ltLastDrawnPS] ? ltLastDrawnPS : null;
    if (ph) { pushLine('  -- pixel shader ' + ph + ' --'); ltDumpTable(ltPShaders[ph], 'PS', ltGetPSC); }
    else pushLine('  (no pixel shader table captured for this draw)');
  }

  // list EVERY constant a shader declares, not a hardcoded guess-list — the interesting name may
  // not be one we predicted (the VS variant actually drawing Hiro turned out to have NO light
  // constants at all, which is what pointed at the pixel shader).
  function ltDumpTable(tab, tag, getter) {
    if (!tab) return;
    var names = [];
    for (var nm in tab) names.push(nm);
    names.sort(function (a, b) { return tab[a].reg - tab[b].reg; });
    for (var i = 0; i < names.length; i++) {
      var name = names[i], c = tab[name];
      if (name === 'v4Bones') { pushLine('  [' + tag + '] v4Bones c0..c' + (c.count - 1) + '  (skinning, do not touch)'); continue; }
      var line = '  [' + tag + '] ' + name + '  c' + c.reg + (c.count > 1 ? '..c' + (c.reg + c.count - 1) : '');
      try {
        var buf = Memory.alloc(16);
        if (getter(S.dev, c.reg, buf, 1) === 0) {
          line += ' = [' + buf.readFloat().toFixed(2) + ' ' + buf.add(4).readFloat().toFixed(2)
                + ' ' + buf.add(8).readFloat().toFixed(2) + ' ' + buf.add(12).readFloat().toFixed(2) + ']';
        }
      } catch (e) {}
      if (ltOverride[name]) line += '  OVERRIDDEN';
      pushLine(line);
    }
  }

  /* ---------- quality settings: a second slider panel ----------
     Same override machinery as `shading`, its own params and its own screen column so the two can
     be open together without overlapping (QS_X shifts right when the shading panel is open).
     Constants verified with Tools/d3d9_dis2.py rather than assumed from their names:
       ScatterFadeFarStart -> `add r2.w, r0.z, -c130.x`  view-space depth minus the fade start,
                              i.e. the distance at which scattered plants begin dropping out
       ScatterFadeFarDist  -> `add r1.w, r1.x, c131.x`   the length of that fade band
     NOTE: engine-level mesh LOD swapping is a config setting, not a shader constant -- main.ini
     `LevelOfDetail=2` stops distance-based mesh swaps outright, which is the fix for models (and
     their shadows) degrading a few steps away. */
  var qsOpen = false, qsDrag = -1;
  var QS_PARAMS = [
    // These are the SCATTER system = GRASS (not the pickable ingredient plants, which are props).
    // ⚠ Turning them DOWN removes grass; turning them UP does NOT extend draw distance. The shader
    // fade can only hide blades the engine already submitted -- scatter is culled CPU-side before
    // the shader runs, so the submit range is a hard ceiling this cannot raise.
    // Live values read AT the draw (shading probe world scatter): FarStart 8000, FarDist 0.
    // ⚠ The live FarStart (8000) does NOT match the level .MAT (4000) -- the engine overrides it per
    // scatter object, which is why patching the .MAT changed nothing.
    // ⚠ FarDist = 0 means grass does not fade, it POPS: tmpfar = (depth-8000)/(0+0.1) saturates
    // immediately past the threshold. A SCALE slider cannot move 0, so the fade band is absolute.
    // CONCLUSION after measuring: raising this does nothing visible. Both scatter shaders are fully
    // OPAQUE at the distances where grass actually vanishes (ScatterNew's far fade starts at 8000;
    // ScatterManual has no far fade at all and saturates to alpha 1 past ~350 units). So the
    // disappearance is the engine not SUBMITTING those objects, not an alpha fade -- every shader
    // threshold is downstream of whatever decides that. Lowering still works, so this stays a
    // reduction-only performance control.
    // (The 14089-unit "furthest grass" measurement does NOT contradict this: |v4EyePosObject| is the
    // distance to an object's ORIGIN, and a scatter object covering a large area can have a distant
    // origin with all its blades near the camera. I misread that as proof grass existed out there.)
    { name: 'ScatterFadeFarStart', label: 'Grass distance', min: 0.2, max: 1, def: 1, scale: true, world: true,
      hint: 'lower = less grass drawn (faster)' },
    { name: 'ScatterFadeFarDist', label: 'Grass fade band', min: 0, max: 4000, def: 0, world: true,
      hint: 'absolute: 0 = hard pop, higher = soft fade' },
    // NOT a shader constant -- D3DRS_ALPHAREF (24), the alpha-test threshold on scatter draws. The
    // game uses 203, which is strict: only strongly-opaque texels survive, so blades render thin.
    // Lowering it keeps more of each blade and thickens the grass. (It does NOT extend draw
    // distance -- that was the theory it was added to test, and the test came back negative.)
    { name: 'ALPHAREF', label: 'Grass thickness', min: 20, max: 203, def: 203, alphaRef: true, world: true,
      hint: 'lower = fuller blades (game uses 203)' },
    { name: 'ScatterFadeNearStart', label: 'Grass near cut', min: 0.5, max: 6, def: 1, scale: true, world: true,
      hint: 'near-camera cull point' },
    { name: 'ScatterFadeNearDist', label: 'Near fade band', min: 0.5, max: 6, def: 1, scale: true, world: true,
      hint: 'length of the near fade' },
    // Separate fade systems, kept as their own sliders so which-affects-what can be OBSERVED rather
    // than inferred (guessing object types from constant names has been wrong every time):
    //   v4ObjectFade                 -> `mul a0.w, r1.w, c3.w`        alpha fade multiplier
    //   gm_vAlphaFadeDistScaleOffset -> `mad r0.xy, r0.w, c5, c5.zwzw` distance -> alpha mapping
    // ⚠ scaled .w before, which is the WRONG component for this. ScatterManual.fx (the grass that
    // fades with distance) reads the BLUE channel:
    //     OUT.v4Tex.z = v4ObjectFade.b;
    //     OUT.col.a   = lerp(OUT.col.a, 1, IN.v4Tex.z);   // higher .b = MORE opaque
    // v4ObjectFade is NOT in the .MAT -- the engine computes it per object from camera distance, so
    // it is the actual distance-fade for props and manual scatter. Scaling ALL components covers
    // both this .b use and the .w use seen in other shaders. Raising it should hold distant grass
    // visible IF the geometry is still being submitted and merely faded.
    { name: 'v4ObjectFade', label: 'Object fade', min: 0.25, max: 6, def: 1, scale: true, world: true,
      hint: 'raise = props/grass stay visible further' },
    { name: 'gm_vAlphaFadeDistScaleOffset', label: 'Fade distance', min: 0.25, max: 4, def: 1, scale: true, world: true,
      hint: 'distance at which fading starts' }
  ];
  var qsVal = {};
  function qsReset() { for (var i = 0; i < QS_PARAMS.length; i++) qsVal[QS_PARAMS[i].name] = QS_PARAMS[i].def; }
  qsReset();

  function qsApply() {
    for (var i = 0; i < QS_PARAMS.length; i++) {
      var pp = QS_PARAMS[i], v = qsVal[pp.name], k = 'qs:' + pp.name;
      if (pp.glossMask) {                      // texture bind, not a shader constant
        ltGloss = (!plOpen || v <= 0) ? 0 : Math.round(v);
        continue;
      }
      if (pp.alphaRef) {                       // render state, not a shader constant
        ltAlphaRef = (!qsOpen || Math.abs(v - pp.def) < 1e-6) ? -1 : Math.round(v);
        continue;
      }
      if (!qsOpen || Math.abs(v - pp.def) < 1e-6) { delete ltOverride[k]; continue; }
      // A param without `scale` is written absolutely -- needed for ScatterFadeFarDist, whose live
      // value is 0 and therefore cannot be scaled into anything.
      ltOverride[k] = pp.scale === false || pp.scale === undefined
        ? { name: pp.name, slot: 0, v: [v, v, v, v], world: !!pp.world }
        : { name: pp.name, slot: 0, v: [v, v, v, v], scale: true, wOnly: !!pp.wOnly, world: !!pp.world };
    }
    if (!qsOpen) {
      for (var ok in ltOrig) {
        if (ok.indexOf('qs:') !== 0) continue;
        ltRestore[ok] = { v: ltOrig[ok], frames: 600 }; delete ltOrig[ok];
      }
    }
  }

  // Sit in a second column when `shading` is also open, so the two panels never overlap.
  // Second column when `shading` is open. 700 clears the shading panel's widest hint text (which
  // reaches ~x706); with both open the quality panel also drops its hint column so the pair still
  // fits a 1280-wide screen.
  function qsX() { return plOpen ? (PL_X + 700) : PL_X; }
  function qsRowY(i) { return 100 + i * 22; }

  function qsDraw() {
    if (!qsOpen) return;
    var x = qsX();
    var wide = !plOpen;                             // room for hints only when alone on screen
    var title = '── QUALITY SETTINGS ';
    for (var t = 0; t < 12; t++) title += '─';
    text(title, x, 58, 0xFFFFE08A);
    text('drag a bar · 1.00 = the level own setting', x, 76, 0xFF6A6A6E);
    for (var i = 0; i < QS_PARAMS.length; i++) {
      var pp = QS_PARAMS[i], v = qsVal[pp.name], y = qsRowY(i);
      var frac = (v - pp.min) / (pp.max - pp.min);
      var cells = 16, filled = Math.max(0, Math.min(cells, Math.round(frac * cells)));
      var bar = '';
      for (var c = 0; c < cells; c++) bar += (c < filled ? '#' : '-');
      var changed = Math.abs(v - pp.def) > 1e-6;
      text(pp.label, x, y, changed ? 0xFF9AE68A : 0xFFBFC4C9);
      text('[' + bar + ']', x + 130, y, changed ? 0xFF9AE68A : 0xFF8A9096);
      text(v.toFixed(2) + 'x', x + 130 + (cells + 3) * S.charW, y, 0xFFE8E8E8);
      var k = 'qs:' + pp.name;
      if (pp.alphaRef) {
        if (changed) text('→ alpha test ' + Math.round(v), x + 130 + (cells + 8) * S.charW, y, 0xFF9AE68A);
        else if (wide) text(pp.hint, x + 130 + (cells + 8) * S.charW, y, 0xFF6A6A6E);
        continue;
      }
      if (!wide) {                                  // narrow mode: bar + value only
        if (changed) {
          var wn0 = ltWriteByShown[k] || 0;
          text(wn0 > 0 ? ('→ ' + wn0) : 'no shader',
               x + 130 + (cells + 8) * S.charW, y, wn0 > 0 ? 0xFF9AE68A : 0xFFD98A80);
        }
      } else if (changed) {
        var wn = ltWriteByShown[k] || 0;
        var bs = ltBaseByShown[k];
        var msg, col;
        if (wn === 0) { msg = 'not on any drawn shader'; col = 0xFFD98A80; }
        else if (bs && Math.abs(pp.wOnly ? bs[3] : bs[0]) < 0.001) { msg = '→ ' + wn + '  base is 0'; col = 0xFFD98A80; }
        else {
          var wrote = pp.scale && bs ? (bs[0] * v) : v;      // what the shader should now receive
          msg = '→ ' + wn + (bs ? ('  ' + bs[0].toFixed(0) + '->' + wrote.toFixed(0)) : '');
          col = 0xFF9AE68A;
        }
        text(msg, x + 130 + (cells + 8) * S.charW, y, col);
      } else {
        text(pp.hint, x + 130 + (cells + 8) * S.charW, y, 0xFF6A6A6E);
      }
    }
    var fy = qsRowY(QS_PARAMS.length) + 10;
    if (wide) {
      text('grass: raising distance is capped - the engine culls blades before the shader', x, fy, 0xFF6A6A6E);
      text('ingredients / props use mesh LOD: set  LevelOfDetail=2  in main.ini', x, fy + 18, 0xFF6A6A6E);
    } else {
      text('main.ini LevelOfDetail=2 for mesh LOD', x, fy, 0xFF6A6A6E);
    }
  }

  function qsMouse(down, dragging) {
    if (!qsOpen) return false;
    var x = qsX(), bx = x + 130, bw = 18 * S.charW;
    for (var i = 0; i < QS_PARAMS.length; i++) {
      var y = qsRowY(i);
      if (S.vy >= y - 4 && S.vy <= y + 16 && S.vx >= bx - 6 && S.vx <= bx + bw + 6) {
        if (down || (dragging && qsDrag === i)) {
          var pp = QS_PARAMS[i];
          var f = Math.max(0, Math.min(1, (S.vx - bx) / bw));
          qsVal[pp.name] = pp.min + f * (pp.max - pp.min);
          qsDrag = i; qsApply();
          return true;
        }
      }
    }
    return false;
  }


  /* ---------- forced mesh LOD ----------
     ZRenderEntry::CalcLODMask(SRenderEntryNotifyInfo*) picks which LOD mesh an object draws. Found
     WITHOUT a code signature: the prototype is an Xbox 360 (PowerPC) build so its bytes are useless
     here, but its PDB gives the vtable SLOT (10), and retail ships full MSVC RTTI -- so
     Tools/find_vtable.py walked `.?AVZRenderEntry@@` -> type descriptor -> complete object locator
     -> vtable at 0x76ccf8, slot 10 = 0x4725c0. Verified by disassembly: __thiscall, `ret 4`, and it
     writes its result to [arg+0x18] (one path from a byte on the object, another after float
     distance maths).
     Overwriting [arg+0x18] after the call forces every object to a chosen LOD. This is what
     LevelOfDetail=2 cannot do -- that only moves the switch distance. */
  // There are TWO implementations of slot 10, found by reading the slot from every ZRenderEntry*
  // vtable in retail (Tools/find_vtable.py):
  //   0x4725c0  Geom / Sprite / Room / Deformer / Light  -> props, plants, scenery
  //   0x4748d0  Bones*                                   -> characters (this is why hooking only
  //                                                         the first left Tengu still swapping)
  var LOD_VAS = [0x4725c0, 0x4748d0];
  // lodForce: -1 off, -2 = "best" (keep only the LOWEST SET BIT of whatever the game computed).
  // A fixed number is wrong by construction: the field is a per-object bitmask of available LOD
  // levels, so a value with no matching mesh makes the object draw NOTHING -- which is exactly what
  // happened when arbitrary values were tried (buildings vanished, then almost everything).
  // The lowest set bit is that object's highest-detail level, whatever levels it happens to have.
  var lodForce = -1, lodHooked = false, lodHits = [0, 0];
  var lodSeen = {};        // histogram of the values the game itself writes, to learn the encoding

  function lodInstall() {
    if (lodHooked) return true;
    var ok = 0;
    for (var i = 0; i < LOD_VAS.length; i++) {
      (function (idx) {
        try {
          Interceptor.attach(dcva(LOD_VAS[idx]), {
            onEnter: function (a) { this.info = a[0]; },
            onLeave: function () {
              if (!this.info || this.info.isNull()) return;
              try {
                var cur = this.info.add(0x18).readU32();
                if (lodForce === -1) {                       // observing only
                  lodSeen[cur] = (lodSeen[cur] || 0) + 1;
                  return;
                }
                var want;
                if (lodForce === -2) {
                  if (!cur) return;                          // nothing selected: leave it alone
                  want = cur & (-cur);                       // lowest set bit = highest detail
                } else {
                  want = lodForce;
                }
                if (want !== cur) this.info.add(0x18).writeU32(want);
                lodHits[idx]++;
              } catch (e) {}
            }
          });
          ok++;
        } catch (e) { log('lod hook ' + idx + ' failed ' + e); }
      })(i);
    }
    lodHooked = ok > 0;
    return lodHooked;
  }


  function mpInstallWrapper() {
    try {
      Interceptor.attach(dcva(MP_WRAP_VA), { onEnter: function (a) {
        if (!mpActive) return;
        mpLastWrap = { param1: a[0], stage: a[1].toInt32(), tex: a[2], retAddr: this.returnAddress };
      }});
    } catch (e) { log('matprobe wrapper hook err ' + e); }
  }
  function mpInstall(dev) {
    if (mpInstalled) return; mpInstalled = true;
    var vt = dev.readPointer();
    mpInstallWrapper();
    Interceptor.attach(vt.add(65 * PS).readPointer(), { onEnter: function (a) {   // SetTexture(stage, tex)
      if (!mpActive) return;
      if (a[1].toInt32() !== 0) return;                 // stage 0 only (the diffuse slot everything here uses)
      var tex = a[2];
      if (tex.isNull()) { mpLastStage0 = null; return; }
      var key = tex.toString();
      if (!(key in mpTexDims)) mpTexDims[key] = mpGetLevelDesc(tex);
      mpLastStage0 = { ptr: key, dims: mpTexDims[key], retAddr: this.returnAddress };
    }});
    Interceptor.attach(vt.add(82 * PS).readPointer(), { onEnter: function (a) {   // DrawIndexedPrimitive
      if (!mpActive || !mpLastStage0 || !mpLastStage0.dims) return;
      var cls = mpClassify(mpLastStage0.dims[0], mpLastStage0.dims[1]);
      if (!cls) return;
      var nv = a[4].toInt32(), pc = a[6].toInt32();
      var dk = nv + ',' + pc, texKey = mpLastStage0.ptr;   // NOTE: named texKey, not ptr — `ptr()` is Frida's global pointer-constructor and must not be shadowed
      // JOINT tracking: many unrelated small textures share the sword's 256x128/128x256 size (icons,
      // hair, props), so "how many distinct textures" alone is noise. What settles it is: for the
      // known signature (244,205 = Hiro's chunk 307), which SPECIFIC pointer(s) is it bound to, and
      // does that same pointer also carry OTHER characters' sword draws?
      var rec = mpHits[cls] = mpHits[cls] || { byPtr: {} };
      var p = rec.byPtr[texKey] = rec.byPtr[texKey] || { total: 0, draws: {} };
      p.total++; p.draws[dk] = (p.draws[dk] || 0) + 1;
      if (mpBudget > 0) { mpBudget--;
        log('matprobe ' + cls + ': tex=' + texKey + ' dims=' + mpLastStage0.dims.join('x') + ' nv=' + nv + ' pc=' + pc); }
      // One-time-per-distinct-callsite capture of WHO called SetTexture right before this exact draw —
      // the same "direct hook, exact returnAddress" trick that found the arrow fire routine earlier.
      var label = MP_WATCH[dk];
      if (label && mpCallsiteBudget > 0) {
        var ra = mpLastStage0.retAddr, raKey = label + '@' + ra;
        if (!mpSeenCallsites[raKey]) {
          mpSeenCallsites[raKey] = true; mpCallsiteBudget--;
          var m = Process.findModuleByName('ninja.exe');
          var staticVA = m ? '0x' + ra.sub(m.base).add(ptr(0x400000)).toUInt32().toString(16) : '?';
          log('matprobe callsite: ' + label + ' (' + dk + ') tex=' + texKey + ' SetTexture called from ' + ra + '  static VA ' + staticVA);
        }
      }
      // ONE LEVEL HIGHER: the wrapper (0x48f160) is mesh-agnostic, so its CALLER and its param1
      // (render-context pointer) are where the actual per-mesh material choice should show up. Log
      // param1's raw value + a short memory dump (likely holds pointers/indices we can trace to a
      // file offset) + who called the wrapper, once per distinct (label, param1) pair.
      if (label && mpWrapBudget > 0 && mpLastWrap) {
        var wKey = label + '@' + mpLastWrap.param1;
        if (!mpWrapSeen[wKey]) {
          mpWrapSeen[wKey] = true; mpWrapBudget--;
          // Don't ASSUME the caller lives in ninja.exe — ask Frida which module actually owns this
          // address (a prior version guessed ninja.exe here and produced a nonsense "static VA" when
          // the real caller turned out to live in a different module entirely).
          var owner = 'unknown', rel = '?';
          try {
            var mm = Process.findModuleByAddress(mpLastWrap.retAddr);
            if (mm) { owner = mm.name; rel = '0x' + mpLastWrap.retAddr.sub(mm.base).toUInt32().toString(16); }
          } catch (e) { owner = 'lookup err ' + e; }
          var dump = '?';
          try {
            var vals = [];
            for (var di = 0; di < 8; di++) vals.push(mpLastWrap.param1.add(di * 4).readPointer());
            dump = vals.join(', ');
          } catch (e) { dump = 'read err ' + e; }
          log('matprobe wrapctx: ' + label + ' (' + dk + ') param1=' + mpLastWrap.param1 +
              ' wrapper-called-from=' + mpLastWrap.retAddr + ' module=' + owner + '+' + rel + '  [param1+0..1C]=' + dump);
        }
      }
    }});

    // --- glow toggle hooks (always installed; act only when a toggle is on) ---
    glowSetRS  = new NativeFunction(vt.add(57 * PS).readPointer(), 'int', ['pointer', 'uint', 'uint']);
    glowSetTSS = new NativeFunction(vt.add(67 * PS).readPointer(), 'int', ['pointer', 'uint', 'uint', 'uint']);  // SetTextureStageState
    Interceptor.attach(vt.add(57 * PS).readPointer(), { onEnter: function (a) {   // SetRenderState(state, value)
      if (glowInternalRS) return;                         // ignore our own calls below
      var st = a[1].toInt32();
      if (st === 27) glowAlpha = a[2].toInt32();          // D3DRS_ALPHABLENDENABLE
      else if (st === 19) glowSrc = a[2].toInt32();       // D3DRS_SRCBLEND
      else if (st === 20) glowDest = a[2].toInt32();      // D3DRS_DESTBLEND
    }});
    Interceptor.attach(vt.add(65 * PS).readPointer(), { onEnter: function (a) {   // SetTexture(stage, tex)
      if (a[1].toInt32() === 0) glowTex = a[2].isNull() ? null : a[2].toString();
    }});
    Interceptor.attach(vt.add(82 * PS).readPointer(), {
      onEnter: function (a) {                             // DrawIndexedPrimitive(...,NumVerts,StartIdx,PrimCount)
        if (!glowActive()) return;
        var sg = a[4].toInt32() + ',' + a[6].toInt32();
        var isSword = !!(glowSwordSet[sg] || glowSwordSet['dip,*']);
        if (!glowAdditive()) { if (isSword && glowTex) glowSwordTexPtr = glowTex; return; }
        if (glowScan) { glowHist[sg] = (glowHist[sg] || 0) + 1; return; }
        if (glowAllHide) { a[6] = ptr(0); return; }
        if (glowSwingHide && (glowSwingSet[sg] || glowSwingSet['dip,*'])) { a[6] = ptr(0); return; }
        // The sword's swing-glow. We must NOT hide it: during attack frames this is the only draw of the
        // sword, so hiding it makes the blade vanish. Instead force it to render like the plain sword —
        // blending off, and colour = the texture straight through (SELECTARG1/TEXTURE). Just turning the
        // blend off renders it dark, because the glow material modulates by a dark diffuse that additive
        // blending was compensating for; selecting the texture directly bypasses that.
        if (glowSwordHide && isSword && glowSetRS && glowSetTSS) {
          glowInternalRS = true;
          try {
            glowSetRS(a[0], 27, 0);                       // ALPHABLENDENABLE off
            glowSetTSS(a[0], 0, 1, 2);                    // COLOROP   = SELECTARG1
            glowSetTSS(a[0], 0, 2, 2);                    // COLORARG1 = TEXTURE
          } catch (e) {}
          glowInternalRS = false;
          this.unglow = a[0];
        }
      },
      onLeave: function () {
        if (!this.unglow || !glowSetRS || !glowSetTSS) return;
        glowInternalRS = true;
        try {
          glowSetRS(this.unglow, 27, glowAlpha);          // restore what the game had
          glowSetTSS(this.unglow, 0, 1, 4);               // COLOROP   = MODULATE (D3D default)
          glowSetTSS(this.unglow, 0, 2, 2);               // COLORARG1 = TEXTURE
        } catch (e) {}
        glowInternalRS = false;
      }
    });
    Interceptor.attach(vt.add(81 * PS).readPointer(), { onEnter: function (a) {   // DrawPrimitive(Type,StartVertex,PrimCount)
      if (!glowActive() || !glowAdditive()) return;
      var sg = 'dp,' + a[3].toInt32();
      if (glowScan) { glowHist[sg] = (glowHist[sg] || 0) + 1; return; }
      if (glowHidden(sg, 'dp,*')) a[3] = ptr(0);
    }});
  }
  function mpTopDraws(p, n) {
    var ks = Object.keys(p.draws).sort(function (a, b) { return p.draws[b] - p.draws[a]; });
    return ks.slice(0, n || 6).map(function (k) { return k + ' x' + p.draws[k]; }).join(', ') + (ks.length > (n || 6) ? ', ...' : '');
  }
  function mpSummary() {
    var out = [];
    for (var cls in mpHits) {
      var rec = mpHits[cls], ptrs = Object.keys(rec.byPtr);
      out.push(cls + ': ' + ptrs.length + ' distinct texture' + (ptrs.length === 1 ? '' : 's'));
      ptrs.sort(function (a, b) { return rec.byPtr[b].total - rec.byPtr[a].total; }).forEach(function (ptr) {
        out.push('  ' + ptr + ' (x' + rec.byPtr[ptr].total + '): ' + mpTopDraws(rec.byPtr[ptr], 6));
      });
    }
    return out.length ? out : ['matprobe: no matching draws seen yet — walk near an enemy with a sword drawn, and near the table/backpack'];
  }
  function mpFind(sigWant) {
    var out = [];
    for (var cls in mpHits) { var rec = mpHits[cls];
      for (var ptr in rec.byPtr) { var p = rec.byPtr[ptr];
        if (sigWant in p.draws) out.push(cls + ' tex=' + ptr + ': ' + sigWant + ' x' + p.draws[sigWant] + '  (that texture also drew: ' + mpTopDraws(p, 8) + ')'); } }
    return out.length ? out : ['matprobe find: signature "' + sigWant + '" not seen yet'];
  }
  // Cache the backbuffer POINTER (for the real-frame check) but immediately release the reference
  // GetBackBuffer added — holding it would block IDirect3DDevice9::Reset and crash the game on a
  // window close/reopen. We only compare the pointer value, never dereference it.
  function cacheBackbuffer(dev) {
    var pp = Memory.alloc(PS);
    if (S.getBB(dev, 0, 0, 0, pp) === 0) {
      var bb = pp.readPointer();
      if (!bb.isNull()) {
        screenFromSurface(bb);                 // CONSOLE_SCALES_TO_BACKBUFFER: before the release
        try { new NativeFunction(bb.readPointer().add(2 * PS).readPointer(), 'uint', ['pointer'])(bb); } catch (e) {} // Release the AddRef
        rtFrameCache = {};               // a reset retires every surface we had judged
        S.bb = bb; log('backbuffer ' + S.bb);
      }
    } else { log('GetBackBuffer failed'); }
  }
  /* IS THIS THE FRAME THE PLAYER SEES? -- OVERLAY_FRAME_BY_SIZE.

     It used to be `rt.equals(S.bb)`: draw only when the bound render target IS the surface
     GetBackBuffer(0, 0) returned. That holds in fullscreen and NEVER holds in a window --

         fullscreen : rt=0xbda32e0 (1920x1080)  bb=0xbda32e0  match=true
         windowed   : rt=0xbdb6f20 (1280x720)   bb=0xbdb7740  match=false

     because a windowed device presents through its own swap chain while GetBackBuffer still
     answers for the implicit one. The gate never passed, so render() never ran, the font was
     never built, and the console simply did not exist on screen.

     A full-size colour target at EndScene time is the frame. The first surface that passes is
     ADOPTED as S.bb, so this costs one GetDesc per device, not one per frame. The cache is
     cleared whenever the size changes or the device resets. */
  var rtFrameCache = {};
  function rtIsFrame(rt) {
    try {
      if (S.bb && rt.equals(S.bb)) return true;
      var key = rt.toString();
      var known = rtFrameCache[key];
      if (known !== undefined) return known;
      var ok = false;
      var d = Memory.alloc(32);
      var getDesc = new NativeFunction(rt.readPointer().add(12 * PS).readPointer(), 'int',
                                       ['pointer', 'pointer']);
      if (getDesc(rt, d) === 0) {
        ok = (d.add(0x18).readU32() === S.sw && d.add(0x1c).readU32() === S.sh);
      }
      rtFrameCache[key] = ok;
      if (ok) {
        S.bb = rt;                      // adopt it: every later frame takes the identity path
        log('overlay: drawing on the ' + S.sw + 'x' + S.sh + ' target the window presents (' +
            rt + ')');
      }
      return ok;
    } catch (e) { return false; }
  }
  /* HOW BIG IS THE PICTURE WE ARE DRAWING ON? -- CONSOLE_SCALES_TO_BACKBUFFER.

     S.sw/S.sh start as a guess (1920x1080) and the whole layout is derived from them: the panel
     height, the line height, the font height (S.sh / 56), the scroll marker at S.sw - 200 and --
     the one that matters -- the INPUT LINE at S.sh - lh - 12. In a 1280x720 window that puts the
     line you are typing on at y 1050, i.e. 330 pixels below the bottom edge: "i cant see the
     command i pasted in as i have another screen res".

     The backbuffer knows its own size. D3DSURFACE_DESC, from IDirect3DSurface9::GetDesc (slot 12
     -- 0..2 IUnknown, 3 GetDevice, 4..6 private data, 7/8 priority, 9 PreLoad, 10 GetType,
     11 GetContainer, 12 GetDesc):

         +0x00 Format   +0x04 Type   +0x08 Usage   +0x0c Pool
         +0x10 MultiSampleType       +0x14 MultiSampleQuality
         +0x18 Width    +0x1c Height

     Called from cacheBackbuffer, which already runs at bind time AND after every device Reset --
     and a Reset is exactly what a resize, a minimise/restore or a mode change produces. */
  function screenFromSurface(surf) {
    try {
      if (!surf || surf.isNull()) return;
      var dsc = Memory.alloc(32);
      var getDesc = new NativeFunction(surf.readPointer().add(12 * PS).readPointer(), 'int',
                                       ['pointer', 'pointer']);
      if (getDesc(surf, dsc) !== 0) return;
      var w = dsc.add(0x18).readU32(), h = dsc.add(0x1c).readU32();
      if (w < 160 || h < 120 || w > 16384 || h > 16384) return;   // not a believable backbuffer
      if (w === S.sw && h === S.sh) return;
      var wasW = S.sw, wasH = S.sh;
      S.sw = w; S.sh = h;
      /* The font height comes from S.sh, so it has to be built again -- otherwise a window gets
         1080p glyphs and the panel's own line height disagrees with them. */
      if (h !== wasH) dropFont();
      rtFrameCache = {};                  // surfaces from the old size mean nothing now
      S.vx = Math.max(0, Math.min(S.sw, S.vx | 0));
      S.vy = Math.max(0, Math.min(S.sh, S.vy | 0));
      log('console: laid out for a ' + w + 'x' + h + ' backbuffer (was ' + wasW + 'x' + wasH +
          ')' + (h !== wasH ? ', font rebuilt' : ''));
    } catch (e) { }
  }
  /* Let go of the font so ensureFont builds one for the new height. Release is IUnknown slot 2;
     dropping the pointer without releasing would leak a video-memory font on every resize. */
  function dropFont() {
    try {
      if (S.font) {
        new NativeFunction(S.font.readPointer().add(2 * PS).readPointer(), 'uint',
                           ['pointer'])(S.font);
      }
    } catch (e) { }
    S.font = null;
    S.drawText = null;
    S.charW = 0;
    S.charH = 0;
  }
  /* ---------- POSE A BODY OURSELVES, on the GPU ----------------------------------------------
     Her idea, and the way out of arguing with the AI: "cant we just use another dynamic prop?
     then add a skeleton". We do not need the engine to pose anything -- a skinned character is
     drawn from a BONE PALETTE uploaded just before its draw call, and this project has edited
     that palette before (Tools/odd_mod.py: SetVertexShaderConstantF, vtbl 94, 3 registers per
     bone, the translation in each row's `w`).

     So: capture the palette the local player is drawn with, and when the body's palette goes up,
     substitute the player's -- re-based from the player's position to the body's. The body is then
     posed exactly like a real ninja, whatever its script is or is not doing, which is the whole
     of "the samurai still got animations" and of the shadow with no model. Once that holds, the
     pose is just DATA, and the remote player's pose can come off the wire instead of from the
     Hiro standing next to us.

     Identification is by position, not by guesswork: a palette's bone translations are in world
     space, so the upload whose first bone sits near the player is the player's, and the one near
     a body we are steering is that body's. */
  /* ⚠ OFF. Measured live: 1,479,468 palette uploads went by and it matched the player ZERO
     times and a body ZERO times -- so the bone translations in those uploads are not the world
     positions this assumed (view-space skinning would explain it), and meanwhile the hook ran
     5000 times a second for nothing. The code stays because the approach is still right; the
     identification has to come from the DRAW CALL rather than from a position before it is worth
     anything. `bodyanim pose on` to experiment. */
  var mpPoseOn = 0;
  var mpPoseCap = null;                // the player's last palette: {regs, data}
  var mpPoseBuf = null;                // scratch we hand to the engine, allocated once
  var mpPoseStat = { seen: 0, mine: 0, theirs: 0, wrote: 0, said: 0 };
  var MP_POSE_MAX = 240;               // registers: 80 bones at 3 each is far more than Hiro needs
  function mpPoseInit() {
    if (!mpPoseBuf) {
      mpPoseBuf = Memory.alloc(MP_POSE_MAX * 16);
      MP_KEEP.push(mpPoseBuf);
      mpPoseCap = { regs: 0, data: Memory.alloc(MP_POSE_MAX * 16) };
      MP_KEEP.push(mpPoseCap.data);
    }
  }
  /* Where the bodies we steer are, and where the player is -- read once per upload burst, since
     reading them per upload would be far too much work in a hot path. */
  var mpPoseWho = { at: 0, me: null, bodies: [] };
  function mpPoseRefresh() {
    var now = Date.now();
    if (now - mpPoseWho.at < 100) return;
    mpPoseWho.at = now;
    try { mpPoseWho.me = worldPlayerPos(); } catch (e) { mpPoseWho.me = null; }
    var list = [];
    for (var k in mpTargets) {
      try {
        var zp = ptr(k);
        list.push({ k: k, p: [worldF32(zp, 0x458), worldF32(zp, 0x45c), worldF32(zp, 0x460)] });
      } catch (e) { }
    }
    mpPoseWho.bodies = list;
  }
  function mpNear(a, b, r) {
    if (!a || !b) return false;
    var dx = a[0] - b[0], dz = a[2] - b[2];
    return (dx * dx + dz * dz) < r * r;
  }
  function hookVsConst(dev) {
    /* ⚠ ATTACH, not replace. A NativeFunction built for a replaced target calls the replacement,
       so "call the original" would have been infinite recursion. onEnter may rewrite an argument
       for the duration of the call, which is all this needs: args[2] is pConstantData.
       (this, StartRegister, pConstantData, Vector4fCount) -- a COM stdcall. */
    var fn = dev.readPointer().add(94 * PS).readPointer();
    Interceptor.attach(fn, { onEnter: function (args) {
      var count = args[3].toInt32();
      var data = args[2];
      try {
        if (mpPoseOn && count >= 9 && count <= MP_POSE_MAX) {
          mpPoseInit();
          mpPoseRefresh();
          /* The first bone's translation: three rows, the w of each (float 3, 7, 11). */
          var tx = data.add(12).readFloat(), ty = data.add(28).readFloat(),
              tz = data.add(44).readFloat();
          var hereIsMe = mpNear([tx, ty, tz], mpPoseWho.me, 220);
          mpPoseStat.seen++;
          if (hereIsMe) {
            mpPoseStat.mine++;
            Memory.copy(mpPoseCap.data, data, count * 16);
            mpPoseCap.regs = count;
            mpPoseCap.at = [tx, ty, tz];
          } else if (mpPoseCap && mpPoseCap.regs === count) {
            for (var bi = 0; bi < mpPoseWho.bodies.length; bi++) {
              var bd = mpPoseWho.bodies[bi];
              if (!mpNear([tx, ty, tz], bd.p, 260)) continue;
              mpPoseStat.theirs++;
              /* THE PLAYER'S POSE, MOVED TO THE BODY. Every bone's translation is shifted by the
                 same offset, so the pose is kept exactly and only its place changes. */
              Memory.copy(mpPoseBuf, mpPoseCap.data, count * 16);
              var ox = bd.p[0] - mpPoseCap.at[0], oy = bd.p[1] - mpPoseCap.at[1],
                  oz = bd.p[2] - mpPoseCap.at[2];
              for (var r = 0; r + 2 < count; r += 3) {
                var o0 = r * 16;
                mpPoseBuf.add(o0 + 12).writeFloat(mpPoseBuf.add(o0 + 12).readFloat() + ox);
                mpPoseBuf.add(o0 + 28).writeFloat(mpPoseBuf.add(o0 + 28).readFloat() + oy);
                mpPoseBuf.add(o0 + 44).writeFloat(mpPoseBuf.add(o0 + 44).readFloat() + oz);
              }
              args[2] = mpPoseBuf;          // the engine uploads OUR pose for this draw
              mpPoseStat.wrote++;
              break;
            }
          }
        }
      } catch (e) { }
    } });
  }

  function hookEndScene(dev) {
    if (S.hooked) return;
    bindDev(dev);
    try { hookVsConst(dev); } catch (e) { log('pose hook failed: ' + e); }
    cacheBackbuffer(dev);
    dnHook(dev);
    // Device gets RESET when the window is closed/reopened or minimized/restored. Hook Reset so
    // we (a) let the font release its video resources first (OnLostDevice) and restore them after
    // (OnResetDevice), and (b) refresh the cached backbuffer pointer. We must NOT hold any surface
    // reference across a Reset or D3D refuses to reset -> the game crashes (even if never opened).
    var reset = dev.readPointer().add(16 * PS).readPointer();   // IDirect3DDevice9::Reset
    Interceptor.attach(reset, {
      onEnter: function () { try { if (S.font) new NativeFunction(S.font.readPointer().add(16 * PS).readPointer(), 'int', ['pointer'])(S.font); } catch (e) {} },
      onLeave: function () { try { if (S.font) new NativeFunction(S.font.readPointer().add(17 * PS).readPointer(), 'int', ['pointer'])(S.font); cacheBackbuffer(dev); } catch (e) {} },
    });
    var endScene = dev.readPointer().add(42 * PS).readPointer();
    Interceptor.attach(endScene, {
      onEnter: function () {
        if (pendingLoad !== null) { var _li = pendingLoad; pendingLoad = null; if (_li !== null) { try { UPCOMING_LEVEL.writeS32(_li); ChangeLevelFn(); } catch (e) { log('load err ' + e); } } }
        if (pendingCheckpoint) { pendingCheckpoint = false; try { ReloadCheckpointFn(); } catch (e) { log('checkpoint err ' + e); } }
        if (pendingBeam) { var pb = pendingBeam; pendingBeam = null;
                           try { beamActorNow(pb.zg, pb.pos); } catch (e) { log('beam err ' + e); } }
        if (p2GyLog > 0) {
          try {
            var gpb = p2PlayerBody();
            if (gpb) {
              p2GyFrame++;
              /* ⚠ THE QUESTION THAT MATTERS: does the CLONE's pelvis bone rise with the
                 player's? the author's clue -- m_vPos.y follows the GROUND you stand on, not your
                 height -- plus the measured pelvis arc (59.4 standing -> ~89 at the peak, about
                 +30) says the jump is ROOT MOTION in the bone matrices. The clone plays the same
                 clip and is stepped by the same slot 160, so its bones SHOULD carry the same
                 rise. If they do, the mesh should already lift and the fault is downstream (our
                 SetMatPos write, or the ground link re-grounding it). If they do NOT, the clip is
                 not delivering root motion to our body at all. Those need opposite fixes, so log
                 both bodies side by side. */
              var jv0 = ptr(gpb).add(0x628).readFloat();
              var pbm = tlU32(ptr(gpb), 0x9c) >>> 0;
              var py1 = pbm ? ptr(pbm).add(0x2ec).readFloat() : 0;
              var pgy = ptr(gpb).add(0x45c).readFloat();
              var cy1 = 0, cgy = 0, cbm = 0;
              if (p2Follow) {
                cbm = tlU32(p2Follow, 0x9c) >>> 0;
                if (cbm) cy1 = ptr(cbm).add(0x2ec).readFloat();
                var cg = tlU32(p2Follow, 4) >>> 0;
                if (cg) cgy = ptr(cg).add(0x28).readFloat();
              }
              if ((p2GyFrame % 6) === 0) {
                log('p2 gy f' + p2GyFrame + '  +0x628=' + jv0.toFixed(2) +
                    '  PLAYER bone=' + py1.toFixed(1) + ' vPos.y=' + pgy.toFixed(1) +
                    '   CLONE bone=' + cy1.toFixed(1) + ' geom.y=' + cgy.toFixed(1));
              }
            }
            p2GyLog--;
          } catch (e) { p2GyLog = 0; }
        }
        /* ===== p2 follow, once per frame on the render thread =====
           STEP FIRST, THEN PLACE. Slot 160 is UpdateAnimations**AndGroundLink** -- the ground link
           snaps the body down -- so writing the position first let it be re-grounded every frame,
           which is why a mirrored jump played the clip but never left the ground. */
        if (p2Follow) {
          try {
            if (!p2UpdFn) {
              p2UpdFn = new NativeFunction(ptr(0x77c124).add(160 * 4).readPointer(),
                                           'void', ['pointer', 'float'], 'thiscall');
            }
              /* THE SCHEDULED NINJA CHANGE. Rebuild, do not write the prim live: the body
                 must wear the model before it is first drawn, which is the one thing that has
                 reliably worked. `p2 go` re-reads the player's model and collection, re-attaches
                 the cloth and sword and resumes following, so it is the whole operation. */
              if (p2NinjaPending && !p2CmdBusy && p2VarSettle <= 0) {
                var wantN = p2NinjaPending; p2NinjaPending = 0;
                p2Where = 'ninja-rebuild';
                p2NinjaSwaps++;
                /* the same target twice means the last rebuild did not take */
                if (p2NinjaWant === wantN) p2NinjaTries++;
                else { p2NinjaWant = wantN; p2NinjaTries = 1; }
                if (p2NinjaTries > 3) {
                  p2AsPlayer = false;
                  p2NinjaTries = 0; p2NinjaWant = 0;
                  pushLine('p2 ninja: giving up on model ' + wantN + ' after 3 rebuilds that did');
                  pushLine('  not take -- following your ninja is OFF so the level does not fill');
                  pushLine('  with frozen bodies. `p2 asplayer on` to try again, `p2 prim` to see');
                  pushLine('  what the clone is actually wearing.');
                  log('p2 ninja: gave up after 3 failed rebuilds for model ' + wantN);
                  return;
                }
                log('p2 ninja: the player is now model ' + wantN + ' -- rebuilding the clone');
                pushLine('p2 ninja: you switched to model ' + wantN + ' -- rebuilding the clone');
                try {
                  p2VarPending = false;        // the new body starts on the player's variant
                  p2VarGrace = 6;
                  p2SmPos = null;
                  /* STASH THE BODY WE HAVE, so this ninja never has to be built twice. A COPY of
                     the item list: `p2 go` empties p2Own in place. */
                  try {
                    var curG = tlU32(p2Follow, 4) >>> 0;
                    var curP = curG ? (tlU32(ptr(curG), 0x68) >>> 0) : 0;
                    if (curP && curP !== wantN) {
                      var ownCopy = null;
                      if (p2Own) {
                        ownCopy = {};
                        for (var ck in p2Own) ownCopy[ck] = p2Own[ck];
                      }
                      p2BodyCache[curP] = { body: p2Follow, last: p2Last, own: ownCopy };
                      log('p2 ninja: kept the ' + curP + ' body for next time');
                    }
                  } catch (eSt) { }
                  var hitN = p2BodyCache[wantN];
                  if (hitN && hitN.body) {
                    /* BRING IT BACK -- no allocation, which is the whole point. It never stopped
                       being wired to its entry or its items; it was only moved away, and the follow
                       tick places it again this frame. */
                    p2Banish(tlU32(p2Follow, 4) >>> 0);
                    p2Follow = hitN.body;
                    p2Last = hitN.last || p2Last;
                    p2Own = hitN.own || p2Own;
                    delete p2BodyCache[wantN];
                    /* the collection belonging to THIS model when this copy has learned it
                       (it is learned when the local player wears that ninja), falling back to the
                       live player's as before */
                    var colR = (p2NetPid !== null) ? p2CollByPrim[wantN] : null;
                    var acR = colR ? colR.coll : 0, tnR = colR ? colR.tn : 0;
                    if (!acR) {
                      var pbR2 = p2PlayerBody();
                      if (pbR2) {
                        acR = tlU32(ptr(pbR2), 0x88) >>> 0;
                        tnR = tlU32(ptr(pbR2), 0x94) >>> 0;
                      }
                    }
                    if (acR) ptr(p2Follow).add(0x88).writeU32(acR);
                    if (tnR) ptr(p2Follow).add(0x94).writeU32(tnR);
                    p2VarPending = true;       // let the mirror re-assert the variant
                    p2NinjaTries = 0; p2NinjaWant = 0;
                    pushLine('p2 ninja: brought back the ' + wantN + ' body (no rebuild)');
                    log('p2 ninja: restored the cached body for model ' + wantN);
                    /* An item captured since this body was built -- Shun's bow, once it has been
                       fired, since a bow attaches only on use -- would otherwise be unavailable
                       until the next rebuild. giveown is idempotent by name, so what it already
                       has is left alone and only the new item is duplicated. */
                    try { runCommand('p2 giveown cloth'); } catch (eG9) { }
                  } else {
                    /* ⚠ FORCE THE MODEL. `p2 go` reads it off the LOCAL player, so a peer who
                       switched ninja had the clone rebuilt as MINE every time -- which looks like
                       the switch simply not happening. p2GoPrim is how `p2 be <prim>` forces one;
                       in mirror mode it is the player's own model anyway. */
                    var goPrimSave = p2GoPrim;
                    if (p2NetPid !== null) p2GoPrim = wantN | 0;
                    try { runCommand('p2 go'); } finally { p2GoPrim = goPrimSave; }
                  /* if the rebuild produced no body there is nothing left to compare the player
                     against, so the swap detection would go quiet and the clone would keep the
                     animations it last had -- say so instead of leaving it a mystery. */
                  }
                  if (!p2Follow) {
                    pushLine('p2 ninja: the rebuild produced NO body -- `p2 go` by hand to see');
                    pushLine('  which step stopped. Following is still on.');
                    log('p2 ninja: rebuild produced no body');
                  } else {
                    /* READ BOTH BACK, exactly as the detection reads them. If they match, the next
                       detection cannot fire and a loop is impossible; if they do not, this names
                       what the build actually produced instead of leaving it to be guessed. */
                    try {
                      var pbV = p2PlayerBody();
                      var pgV = pbV ? (tlU32(ptr(pbV), 4) >>> 0) : 0;
                      var ppV = pgV ? (tlU32(ptr(pgV), 0x68) >>> 0) : 0;
                      /* ⚠ AGAINST THE MODEL THAT WAS ASKED FOR. Comparing the clone with the
                         LOCAL player's prim read 4779 == 4779 as "settled" while the target was
                         5205, so the try counter reset and a rebuild loop could never end. */
                      if (p2NetPid !== null) ppV = wantN | 0;
                      var cgV = tlU32(p2Follow, 4) >>> 0;
                      var cpV = cgV ? (tlU32(ptr(cgV), 0x68) >>> 0) : 0;
                      log('p2 ninja: after the rebuild -- player 0x' + ppV.toString(16) +
                          '@0x' + (pbV >>> 0).toString(16) + ' prim ' + ppV +
                          ', clone 0x' + (p2Follow.toUInt32() >>> 0).toString(16) +
                          ' prim ' + cpV +
                          (ppV === cpV ? '  (match, settled)'
                                       : '  <<< STILL DIFFERENT, it will try again'));
                      if (ppV === cpV) { p2NinjaTries = 0; p2NinjaWant = 0; }
                      else {
                        pushLine('p2 ninja: the clone came out as ' + cpV + ', not ' + ppV);
                      }
                    } catch (eV) { }
                  }
                } catch (eNs) {
                  log('p2 ninja: rebuild threw ' + eNs);
                  pushLine('p2 ninja: the rebuild failed -- ' + eNs);
                }
                /* no early return: the rest of the tick re-reads p2Follow and places the NEW
                   body this same frame, which is what the variant rebuild does -- and returning
                   from the EndScene hook would skip the console overlay for a frame. */
              }
              /* the scheduled variant rebuild, before anything else this frame */
              if (p2VarPending && !p2CmdBusy && p2VarSettle <= 0) {
                p2VarPending = false;
                p2VarCool = p2VarCoolFrames;   // short: the hat must arrive WITH the animation
                p2Where = 'variant-rebuild';
                /* STEP BY STEP, each with its own tag. "missing argument" is a frida
                   NativeFunction arity error, it carries no JS stack, and the identical sequence
                   works when typed at the console -- so label the steps and let the log name the
                   failing one instead of guessing a third time. */
                var vstep = 'start', varT0 = Date.now();
                try {
                  var pbA2 = p2PlayerBody();
                  if (pbA2) {
                    vstep = 'write variant';
                    var wantA = tlU32(ptr(pbA2), 0x4c) >>> 0;
                    if (p2NetPid !== null) {
                      var prW = p2NetPeer(p2NetPid);
                      if (prW && (prW.vid | 0)) wantA = (prW.vid | 0) >>> 0;   // the hat THEY wear
                    }
                    ptr(p2Follow).add(0x4c).writeU32(wantA);
                    vstep = 'write varflags';
                    ptr(p2Follow).add(0x98).writeU32(tlU32(ptr(pbA2), 0x98) >>> 0);
                    vstep = 'clear draw id';
                    /* ⚠ read the geom HERE, not from `fg`. This block runs before `fg` is
                       assigned further down the tick, and `var` hoisting made it undefined --
                       ptr(undefined) throws frida's "missing argument", which is what the step
                       tagging caught. */
                    var gA2 = ptr(tlU32(p2Follow, 4) >>> 0);
                    gA2.add(0x58).writeU16(0);
                    var ctA = tlU32(gA2, 0x3c) >>> 0;
                    if (ctA & 0x1000) gA2.add(0x3c).writeU32((ctA & ~0x1000) >>> 0);
                    p2VarSwaps++;
                    log('p2 variant: player -> ' + wantA + ', rebuilding the draw entry');
                    /* ⚠ USE THE COMMANDS. Inlining the assigner + AttachGeom myself
                       (p2QuietRebuild) left the clone with no draw entry and it VANISHED when the
                       hat went on -- `p2 draw` / `p2 attach fresh` evidently do more than the two
                       calls I copied. And the stutter is not chatter: pushLine is local, no IPC,
                       so the cost is the engine rebuilding draw data, which is inherent. */
                    vstep = 'runCommand(p2 draw)';
                    runCommand('p2 draw');
                    vstep = 'runCommand(p2 attach fresh)';
                    runCommand('p2 attach fresh');
                    vstep = 'log result';
                    /* did the rebuild actually grant an entry, and in which frame? `p2 draw`
                       reports to the overlay only, so the outcome never reached the log -- and
                       whether the hat arrives WITH the animation depends on exactly this. */
                    try {
                      var gidA = ptr(tlU32(p2Follow, 4) >>> 0).add(0x58).readU16();
                      log('p2 variant: rebuild done, clone draw id ' + gidA +
                          (gidA ? '' : '  <<< NO ENTRY -- the clone is invisible this frame'));
                    } catch (eL2) { }
                    vstep = 'grace';
                    try {
                      log('p2 variant: rebuild took ' + (Date.now() - varT0) + 'ms' +
                          ' (frame budget at 150fps is ~7ms)');
                    } catch (eT3) { }
                    /* the new entry is not readable yet; place from the navmesh for a few frames
                       and re-seed the smoothing so no NaN can reach SetMatPos */
                    p2VarGrace = 6;
                    p2SmPos = null;
                    vstep = 'reattach items';
                    /* the rebuild strips the attached items (they hang off the body's entry); the
                       hat stays because it is part of the model variant */
                    p2ReattachOwned('the variant rebuild');
                    vstep = 'done';
                  }
                } catch (eVr) {
                  log('p2 variant: rebuild threw at [' + vstep + ']: ' + eVr);
                }
              }
            p2Where = 'step(slot160)';
            if (!p2StepOff) p2UpdFn(p2Follow, -1.0);   /* -1.0 measured in all 3161 captured engine calls */
            p2UpdN++;
          } catch (e) { p2Follow = null; log('p2 follow: step threw, stopped -- ' + e); }
        }
        if (p2Follow) {
          try {
            var fg = tlU32(p2Follow, 4) >>> 0;
            var fpl = p2PlayerBody();
            if (fg && fpl) {
              var fgp = ptr(fg), fplp = ptr(fpl);
              var px = fplp.add(0x458).readFloat();
              var py = fplp.add(0x45c).readFloat();
              var pz = fplp.add(0x460).readFloat();
              /* facing from the movement delta: turning here is movement-based, not camera-based,
                 and the geom's m_mMat is NOT the orientation (byte-identical over a full circle).
                 ⚠ THE THRESHOLD IS THE WHOLE BUG behind "the clone randomly turns around when
                 hitting while standing still": at 0.5 units the delta while standing is noise,
                 so its direction is arbitrary and a hit's jitter could spin the body. Raise it,
                 and refuse a near-reversal unless the step is unambiguously real -- jitter then
                 cannot flip the facing, while a genuine turn still lands immediately. */
              var dx = px - p2PrevPos[0], dz = pz - p2PrevPos[2];
              var dl = Math.sqrt(dx * dx + dz * dz);
              if (dl > p2FaceMin) {
                var ndx = dx / dl, ndz = dz / dl;
                var fdot = ndx * p2Dir[0] + ndz * p2Dir[2];
                if (fdot > -0.2 || dl > p2FaceTrust) {
                  p2Dir[0] = ndx; p2Dir[1] = 0; p2Dir[2] = ndz;
                } else { p2FaceRej++; }
              }
              p2PrevPos = [px, py, pz];
              /* ===== THE PEER, READ BEFORE THE BASIS IS BUILT =====
                 ⚠ The 3x3 is built from p2Dir a few lines below. The heading override used to sit
                 further down, inside the block that takes their position, so the matrix was built
                 from the LOCAL movement delta every frame and their heading only landed in p2Dir
                 afterwards -- which is why the clone still turned a little with this player's
                 camera. Read them here, ease the heading, and let the basis use it. */
              /* ⚠ EVERY FRAME, not in the blend hook: that hook goes silent for the whole of
                 an attack, which would freeze the position we send mid-swing. */
              try { p2MySampleB(fplp.toUInt32() >>> 0); } catch (eSB) { }
              /* WHICH CLIP IS THE JUMP? The render entry carries the height (the navmesh position
                 does not move vertically), so while this player is off the ground whatever clip it
                 is playing is its jump -- and the variant follows from the sword state, because
                 that is the clip the engine chose for it. */
              try {
                if (p2MyClipA && p2MyEntry && (p2MyEntry[1] - py) > 25) {
                  var jb = (p2MyWBone === 31 || p2MyWBone === 34) ? p2MyWBone : 34;
                  if (p2JumpHdr[jb] !== p2MyClipA) {
                    p2JumpHdr[jb] = p2MyClipA;
                    if (!p2JumpSaid) {
                      p2JumpSaid = true;
                      log('p2 netanim: learned a jump clip (0x' + (p2MyClipA >>> 0).toString(16) +
                          ', sword bone ' + jb + ') for a peer whose own will not resolve');
                    }
                  }
                }
              } catch (eJ) { }
              var prEarly = (p2NetPid !== null && p2NetPlaceWarm <= 0 && !p2NetArmAt)
                            ? p2NetPeer(p2NetPid) : null;
              if (prEarly && typeof prEarly.h === 'number' && isFinite(prEarly.h)) {
                var hT = prEarly.h;
                if (p2NetYaw === null) p2NetYaw = hT;
                else {
                  var dH = hT - p2NetYaw;
                  while (dH > Math.PI) dH -= Math.PI * 2;
                  while (dH < -Math.PI) dH += Math.PI * 2;
                  p2NetYaw += dH * 0.35;      /* their heading arrives 20 times a second */
                }
                p2Dir[0] = Math.sin(p2NetYaw); p2Dir[1] = 0; p2Dir[2] = Math.cos(p2NetYaw);
              }
              /* WHICH COLLECTION DOES THIS MODEL WANT? Learned from the local player as it wears
                 each ninja: one comparison and, on a change, one dictionary write. It is what lets
                 a clone rebuilt as another ninja keep that ninja's animations. */
              try {
                var lpG = tlU32(fplp, 4) >>> 0;
                var lpP = lpG ? (tlU32(ptr(lpG), 0x68) >>> 0) : 0;
                if (lpP && lpP !== p2CollSeenPrim) {
                  p2CollSeenPrim = lpP;
                  var lpC = tlU32(fplp, 0x88) >>> 0;
                  if (lpC) p2CollByPrim[lpP] = { coll: lpC, tn: tlU32(fplp, 0x94) >>> 0 };
                }
              } catch (eCB) { }
              if (!p2SetFn) {
                p2SetFn = new NativeFunction(ptr(0x77c124).add(31 * 4).readPointer(),
                                             'void', ['pointer', 'pointer', 'pointer'], 'thiscall');
                p2SetM = Memory.alloc(36); p2SetP = Memory.alloc(12);
              }
              var ya = p2YawOff * Math.PI / 180.0;
              var ca = Math.cos(ya), sa = Math.sin(ya);
              var rdx = p2Dir[0] * ca - p2Dir[2] * sa;
              var rdz = p2Dir[0] * sa + p2Dir[2] * ca;
              var col = p2YawFlip ? [rdz, 0, -rdx, 0, 1, 0, rdx, 0, rdz]
                                  : [rdz, 0, rdx, 0, 1, 0, -rdx, 0, rdz];
              if (p2Swap) {   /* carry the engine's det = -1 axis swap, or it renders inside-out */
                var t0 = col[0], t3 = col[3], t6 = col[6];
                col[0] = col[2]; col[3] = col[5]; col[6] = col[8];
                col[2] = t0; col[5] = t3; col[8] = t6;
              }
              for (var m = 0; m < 9; m++) p2SetM.add(m * 4).writeFloat(col[m]);
              /* THE REAL FACING. The movement-delta path above cannot be right while standing
                 (no delta, or a noise-direction delta) which is both the wrong spawn facing and
                 the flip-on-hit. The entry's own 3x3 IS what the renderer orients the player
                 with, det -1 included, so copy it verbatim. `p2 facesrc delta` goes back. */
              if (p2FaceSrc === 'entry' && p2NetPid === null) {
                var em = p2EntryMat(fplp);
                if (em) {
                  for (var m3 = 0; m3 < 9; m3++) p2SetM.add(m3 * 4).writeFloat(em[m3]);
                  p2FaceEntryOk++;
                } else { p2FaceEntryMiss++; }
              }
              /* PLACEMENT FROM THE RENDER ENTRY, all three axes. px/py/pz above are the
                 NAVMESH node (m_Entity, PF4::ZMetaNode) -- a pathfinding projection that does
                 not move for root motion, which is why the clone neither jumped nor stepped
                 forward into a sword swing. The entry's object-to-world has all of it.
                 Facing deliberately still uses the navmesh delta, so that tuned path is
                 untouched. A stale entry reads as a wild position, so it is only trusted when
                 it agrees with the navmesh node to within 600 units. */
              var bpx = px, bpy = py, bpz = pz, entryPlaced = false;
              if (p2VarGrace > 0) p2VarGrace--;
              if (p2JumpSrc === 'entry' && p2VarGrace <= 0) {
                var ep3 = p2EntryPos(fplp);
                if (ep3 && Math.abs(ep3[0] - px) < 600 && Math.abs(ep3[2] - pz) < 600 &&
                    Math.abs(ep3[1] - py) < 600) {
                  /* `p2 entryxz off` keeps the entry's Y (jump, Q) but takes X/Z from the
                     navmesh node, to test whether entry-driven X/Z is what looks jittery */
                  if (p2EntryXZ) { bpx = ep3[0]; bpz = ep3[2]; }
                  bpy = ep3[1];
                  entryPlaced = true;
                  if (p2EntryBase === null) p2EntryBase = ep3[1];
                  var jj = ep3[1] - p2EntryBase;
                  if (jj > p2JumpMax) p2JumpMax = jj;
                }
              }
              /* ===== the source: the local player, or a session peer =====
                 In netfollow mode the peer's position is absolute and arrives at the server's
                 20 Hz, so the follow offset does not apply and the smoothing below (which is
                 framerate-independent and already tuned for a stepped source) carries it. */
              var ofsN = p2FollowOfs;
              if (p2NetPid !== null) {
                var prN = p2NetPeer(p2NetPid);
                /* ⚠ THE FIRST FRAMES BELONG TO THE LOCAL FOLLOW. A body built this same tick is
                   still being wired up, and teleporting it across the level is what asserted. */
                if (prN && p2NetPlaceWarm > 0) {
                  p2NetPlaceWarm--;
                  if (p2NetPlaceWarm === 0) {
                    try {
                      var ce = p2EntryPos(p2Follow);
                      p2SmPos = ce ? [ce[0], ce[1], ce[2]] : null;
                    } catch (eSe) { p2SmPos = null; }
                    log('p2 netfollow: settled -- taking their position and facing now');
                  }
                  prN = null;
                }
                /* ⚠ A PEER WHO HAS GONE DOES NOT DRIVE A BODY. One copy crashed and the
                   other kept steering its clone from the last record for thirteen seconds. When
                   they stop appearing in the snapshot, hand the clone back to the local follow. */
                if (!prN && p2NetPid !== null) {
                  if (!p2NetGoneAt) p2NetGoneAt = Date.now();
                  else if (Date.now() - p2NetGoneAt > 3000) {
                    log('p2 netfollow: player ' + p2NetPid + ' is gone -- hiding their body');
                    pushLine('p2 netfollow: player ' + p2NetPid + ' left -- their body is hidden');
                    p2NetPid = null; p2NetGoneAt = 0; p2SmPos = null;
                    p2NetAutoTries = 0; p2NetArmAt = 0;
                    /* ⚠ THE BODY STAYS OWNED, AND GOES OUT OF SIGHT. Clearing p2NetOwned handed
                       the clone back to the LOCAL follow, so a player who disconnected left their
                       ninja standing in the level, trailing the person still playing -- The author:
                       "second players model is still in the game even tho they disconnected".
                       Keeping it owned with placedOnce cleared drives it to the hidden position
                       every frame (the same one a fresh clone waits at: a valid basis at
                       y=-100000, because a body that is simply not placed asserts at 0x435131).
                       It is then already built and already warm if someone joins and takes it. */
                    p2NetOwned = true; p2NetPlacedOnce = false;
                  }
                } else if (prN) { p2NetGoneAt = 0; }
                if (prN) p2NetAnimA(prN);        // their clips and their attacks
                if (prN) p2NetSheath(prN);       // and the sword where theirs is
                if (prN && prN.p && prN.p.length === 3 &&
                    isFinite(prN.p[0]) && isFinite(prN.p[1]) && isFinite(prN.p[2])) {
                  bpx = prN.p[0]; bpy = prN.p[1]; bpz = prN.p[2];
                  /* ⚠ THEIR RENDER ENTRY WHEN THEY SEND IT. `p` is the navmesh position, which
                     does not move for root motion -- so a remote jump was flattened to the
                     ground. Trusted only when it agrees with the navmesh position to within 600
                     units, which is the rule the local entry path already uses. */
                  if (prN.pe && prN.pe.length === 3 && isFinite(prN.pe[0]) &&
                      Math.abs(prN.pe[0] - bpx) < 600 && Math.abs(prN.pe[1] - bpy) < 600 &&
                      Math.abs(prN.pe[2] - bpz) < 600) {
                    bpx = prN.pe[0]; bpy = prN.pe[1]; bpz = prN.pe[2];
                  }
                  entryPlaced = true;          // absolute already; no jump offset to add
                  if (p2NetOwned && !p2NetPlacedOnce) {
                    p2NetPlacedOnce = true;
                    p2SmPos = null;            // snap to them; never ease in from where it was built
                    log('p2 netfollow: showing the body at their position for the first time');
                  }
                  ofsN = [0, 0, 0];
                  p2NetSeen++;
                  /* their facing was applied before the basis was built, further up */
                  /* and WHICH NINJA they are -- compared against the model the clone is ACTUALLY
                     WEARING. Against a remembered number, the first snapshot after a build always
                     read as a change and rebuilt the body just built, for ever. */
                  if (prN.prim && p2NetPlaceWarm <= 0 && p2VarGrace <= 0 && !p2NinjaPending) {
                    var wearN = 0;
                    try {
                      var cgN2 = tlU32(p2Follow, 4) >>> 0;
                      wearN = cgN2 ? (tlU32(ptr(cgN2), 0x68) >>> 0) : 0;
                    } catch (eW) { wearN = 0; }
                    if (wearN && (prN.prim | 0) !== wearN) {
                      p2NetPrim = prN.prim | 0;
                      p2NinjaPending = p2NetPrim;
                      log('p2 netfollow: they are model ' + p2NetPrim + ', the clone wears ' +
                          wearN + ' -- rebuilding');
                    } else { p2NetPrim = prN.prim | 0; }
                  }
                }
              }
              /* ===== interpolate between source updates =====
                 The source (the player's render entry) advances on every OTHER frame, so writing
                 it raw makes the clone hop ~6 units at half the frame rate. Ease toward the
                 target instead. A big delta is a teleport, not motion, so it snaps. */
              var tgx = bpx + ofsN[0];
              var tgy = bpy + ofsN[1] + (entryPlaced ? 0 : jy);
              var tgz = bpz + ofsN[2];
              if (p2Smooth > 0 && p2Smooth < 1) {
                /* RESCALE THE GAIN BY THE REAL FRAME TIME. A fixed per-frame gain is not
                   framerate-independent: 0.2 at the ~150fps measured here settles in ~30ms, but
                   the same 0.2 at 60fps takes ~75ms and trails visibly. That matters for server
                   play, where the machine's frame rate is not ours to assume. */
                var nowSm = Date.now();
                p2SmDt = p2SmLast ? (nowSm - p2SmLast) : P2_SM_REF_MS;
                p2SmLast = nowSm;
                if (!(p2SmDt > 1)) p2SmDt = 1;
                if (p2SmDt > 100) p2SmDt = 100;      // a hitch must not produce a wild gain
                var gEff = 1 - Math.pow(1 - p2Smooth, p2SmDt / P2_SM_REF_MS);
                if (!p2SmPos) p2SmPos = [tgx, tgy, tgz];
                var dsm = Math.abs(tgx - p2SmPos[0]) + Math.abs(tgy - p2SmPos[1]) +
                          Math.abs(tgz - p2SmPos[2]);
                if (dsm > 300) { p2SmPos = [tgx, tgy, tgz]; p2SmSnap++; }
                else {
                  p2SmPos[0] += (tgx - p2SmPos[0]) * gEff;
                  p2SmPos[1] += (tgy - p2SmPos[1]) * gEff;
                  p2SmPos[2] += (tgz - p2SmPos[2]) * gEff;
                }
                tgx = p2SmPos[0]; tgy = p2SmPos[1]; tgz = p2SmPos[2];
              } else { p2SmPos = null; p2SmLast = 0; }
              p2SetP.writeFloat(tgx);
              /* the jump: the whole-body vertical offset at player +0x628, measured against its
                 standing baseline (see P2_JUMP_OFS) */
              var jy = 0;
              try {
                if (p2JumpSrc === 'entry') {
                  /* handled above by the full-position path; only reached if the entry was
                     unavailable or disagreed with the navmesh node, in which case fall back to
                     the entry's Y alone. */
                  if (!entryPlaced) {
                    var ey = p2EntryY(fplp);
                    if (ey !== null) {
                      if (p2EntryBase === null) p2EntryBase = ey;
                      jy = ey - p2EntryBase;
                      if (!(jy > -400 && jy < 400)) jy = 0;
                      if (jy > p2JumpMax) p2JumpMax = jy;
                    }
                  }
                } else if (p2JumpSrc === 'bone') {
                  /* the player's real vertical travel, measured on the player itself. No scale:
                     the number is already in world units -- `p2 pal` measured the same travel at
                     the GPU as 116.12. The dip is kept rather than clamped away, because the body
                     really does drop at the crouch and the landing. */
                  var by = p2BoneAt(fplp, p2BoneIdx);
                  if (by !== null) {
                    if (p2BoneBase === null) p2BoneBase = by;
                    jy = by - p2BoneBase;
                    if (jy > p2JumpMax) p2JumpMax = jy;
                  }
                } else if (p2JumpBase) {
                  jy = (p2JumpBase - fplp.add(P2_JUMP_OFS).readFloat()) * p2JumpScale;
                  if (!(jy > 0)) jy = 0;
                  if (jy > p2JumpMax) p2JumpMax = jy;
                }
              } catch (e) { }
              p2SetP.add(4).writeFloat(tgy);
              p2SetP.add(8).writeFloat(tgz);
              /* VALIDATE BEFORE CALLING THE ENGINE. SetMatPos asserts (int3) on an invalid
                 transform, and because p2SmPos accumulates with +=, a single non-finite frame
                 poisons it permanently -- which is how one bad frame entering the hat turned into
                 1000+ asserts. Reset the accumulator and fall back to the raw target; skip the
                 call outright if even that is not finite. */
              var okXform = true;
              for (var vi = 0; vi < 9; vi++) {
                var mvv = p2SetM.add(vi * 4).readFloat();
                if (!(mvv === mvv) || Math.abs(mvv) > 1e6) { okXform = false; break; }
              }
              if (okXform) {
                for (var vj = 0; vj < 3; vj++) {
                  var pvv = p2SetP.add(vj * 4).readFloat();
                  if (!(pvv === pvv) || Math.abs(pvv) > 1e7) { okXform = false; break; }
                }
              }
              if (!okXform) {
                p2SmPos = null;                       // the accumulator is the usual culprit
                p2BadXform++;
                var rawOk = (px === px) && (py === py) && (pz === pz);
                if (rawOk) {
                  p2SetP.writeFloat(px + p2FollowOfs[0]);
                  p2SetP.add(4).writeFloat(py + p2FollowOfs[1]);
                  p2SetP.add(8).writeFloat(pz + p2FollowOfs[2]);
                  for (var vk = 0; vk < 9; vk++) {
                    var mvk = p2SetM.add(vk * 4).readFloat();
                    if (!(mvk === mvk) || Math.abs(mvk) > 1e6) {
                      /* fall back to the engine's own base orientation rather than garbage */
                      p2SetM.add(vk * 4).writeFloat(vk === 2 || vk === 4 || vk === 6 ? 1.0 : 0.0);
                    }
                  }
                  okXform = true;
                }
                if (p2BadXform <= 5) {
                  log('p2 follow: non-finite transform rejected (' + p2BadXform +
                      ') -- smoothing reset' + (rawOk ? ', using the raw position' : ', SKIPPED'));
                }
              }
              /* ⚠ AN OWNED BODY IS NEVER PLACED FROM LOCAL DATA. Before the first peer
                 position it is not placed at all -- it stays where it was built and is pushed out
                 of sight every frame, so neither our follow path nor the engine's own update can
                 show it standing next to this player. */
              /* ⚠ HIDDEN MEANS PLACED SOMEWHERE ELSE, NOT UNPLACED. Skipping the placement for
                 an owned body left nothing writing its 3x3 -- and a body fresh from the build has
                 a zero matrix, which the engine then tried to derive a rotation from: the assert
                 at 0x435131, in the same millisecond as the build. So it is placed with the unit
                 basis already computed this frame, at a position nobody can see; the first real
                 peer position brings it into view. */
              if (okXform && p2NetOwned && !p2NetPlacedOnce) {
                try {
                  p2SetP.writeFloat(0.0);
                  p2SetP.add(4).writeFloat(-100000.0);
                  p2SetP.add(8).writeFloat(0.0);
                } catch (eHp) { }
              }
              if (okXform) {
                p2Where = (p2NetOwned && !p2NetPlacedOnce) ? 'place(hidden)' : 'place(slot31)';
                p2SetFn(p2Follow, p2SetM, p2SetP);
              }
              p2Where = 'after-place';
              /* SetMatPos sets control bit 0x100000 and the body renders half see-through with
                 it; a one-shot clear never survived a frame, so strip it here every time */
              var cw = tlU32(fgp, 0x3c) >>> 0;
              if (cw & 0x100000) fgp.add(0x3c).writeU32((cw & ~0x100000) >>> 0);
              /* ===== the clone's RENDER ENTRY, written directly =====
                 Our write above lands on the GEOM, and the engine rebuilds the clone's entry
                 from it during its own update pass -- so whether the renderer sees this frame's
                 position depends on that pass's timing. Writing the entry too takes the timing
                 out of it. The block exists TWICE (mat[9]+pos[3] at +0x10 and again at +0x40),
                 so both copies are set or the renderer can pick up the stale one. */
              if (p2EntryWrite) {
                try {
                  var ceW = p2EntryByDrawId(fg);
                  if (ceW) {
                    var cep = ptr(ceW);
                    for (var mw = 0; mw < 9; mw++) {
                      var mv = p2SetM.add(mw * 4).readFloat();
                      cep.add(0x10 + mw * 4).writeFloat(mv);
                      cep.add(0x40 + mw * 4).writeFloat(mv);
                    }
                    for (var pw = 0; pw < 3; pw++) {
                      var pv = p2SetP.add(pw * 4).readFloat();
                      cep.add(0x34 + pw * 4).writeFloat(pv);
                      cep.add(0x64 + pw * 4).writeFloat(pv);
                    }
                  }
                } catch (eW) { }
              }
              /* ===== the jitter measurement =====
                 pe = the player's entry position (what we place from)
                 gw = what we just wrote to the clone's geom
                 ce = the clone's OWN entry position, i.e. what the renderer will use */
              if (p2JitN > 0) {
                p2JitFrame++;
                /* a STRIDE, so a long window stays readable: `p2 jitter 500 10` spans ~35s at
                   150fps instead of 3.5s. The first trace missed the hat entirely for want of
                   this. */
                var jitSkip = (p2JitStride > 1 && (p2JitFrame % p2JitStride) !== 0);
                if (!jitSkip) {
                  p2JitN--;
                  try {
                  var ceR = p2EntryByDrawId(fg);
                  var cx = 0, cy = 0, cz = 0;
                  if (ceR) {
                    cx = ptr(ceR).add(0x34).readFloat();
                    cy = ptr(ceR).add(0x38).readFloat();
                    cz = ptr(ceR).add(0x3c).readFloat();
                  }
                  /* ALSO the attachment pointers and the navmesh position: riding the hat may
                     attach the player to it, in which case the hat carries the world transform
                     and her own entry stops moving -- which would freeze the clone's source. */
                  var peR = p2EntryByDrawId(tlU32(fplp, 4) >>> 0);
                  log('p2 jit ' + p2JitFrame +
                      ' pe ' + bpx.toFixed(2) + ',' + bpy.toFixed(2) + ',' + bpz.toFixed(2) +
                      ' nav ' + px.toFixed(2) + ',' + py.toFixed(2) + ',' + pz.toFixed(2) +
                      ' gw ' + fgp.add(0x24).readFloat().toFixed(2) + ',' +
                      fgp.add(0x28).readFloat().toFixed(2) + ',' +
                      fgp.add(0x2c).readFloat().toFixed(2) +
                      ' ce ' + cx.toFixed(2) + ',' + cy.toFixed(2) + ',' + cz.toFixed(2) +
                      ' pAtt 0x' + (tlU32(fplp, 0x130) >>> 0).toString(16) +
                      ' peEnt 0x' + (peR >>> 0).toString(16) +
                      ' peAtt 0x' + (peR ? (tlU32(ptr(peR), 0x98) >>> 0).toString(16) : '0') +
                      (ceR ? '' : ' (clone has NO entry this frame)'));
                  } catch (eJ) { }
                }
              }
              p2SheathTick();          // sword into the holster and back out, mirrored
              /* WHICH NINJA IS THE PLAYER NOW? One word, once a frame. The wheel, a script and a
                 cut-scene all end the same way: the player's geom carries a different PrimId. */
              if (p2AsPlayer && p2NetPid === null && !p2NinjaPending) {
                try {
                  var pgW = tlU32(fplp, 4) >>> 0;
                  var ppW = pgW ? (tlU32(ptr(pgW), 0x68) >>> 0) : 0;
                  var cgW = tlU32(p2Follow, 4) >>> 0;
                  var cpW = cgW ? (tlU32(ptr(cgW), 0x68) >>> 0) : 0;
                  if (ppW && cpW && ppW !== cpW) {
                    p2NinjaPending = ppW;
                    /* the POINTERS too: the detection read 4991 and the build read 4779 one
                       millisecond later from the same field, so the body object itself may be
                       changing -- `p2 bind entity` shares the player's m_pGameEntity, and if
                       anything ever made [[0x86382c]+0xa2c] point at the clone, p2PlayerBody()
                       would start answering with the clone's own prim. */
                    log('p2 ninja: player 0x' + (fplp.toUInt32() >>> 0).toString(16) + ' prim ' +
                        ppW + ' vs clone 0x' + (p2Follow.toUInt32() >>> 0).toString(16) +
                        ' prim ' + cpW + ' -> rebuild (try ' +
                        (p2NinjaWant === ppW ? p2NinjaTries + 1 : 1) + ')');
                  }
                } catch (eNw) { }
              }
              /* MIRROR THE VARIANT. The variant selects which model parts draw, and the hat
                 is variant 2 -- so when the player puts the hat on or takes it off, the clone
                 follows. The entry byte is re-asserted because the draw entry is re-granted.
                 `p2 variant <n>` overrides this until `p2 variant off`. */
              /* ⚠ NOT WHILE THE BODY IS SETTLING. A variant change schedules a REBUILD, which
                 drops and re-grants the draw entry and re-attaches the items -- and every crash
                 of this shape (0x45e00a, the assert that walks a list of entries) has landed ten
                 to thirty frames after the takeover, which is inside the settling window. The
                 animation and the sheath already wait it out; so does this now. */
              /* ⚠ THE COUNTERS TICK REGARDLESS. They are housekeeping, and the takeover's own
                 precondition is "p2VarSettle > 0 means wait" -- so gating them with the settle
                 window stopped the number the takeover was waiting for from ever changing. Two
                 builds, no takeovers, a half-hidden body animated by the local mirror. Only the
                 DETECTION and the rebuild wait for the settle, which is what the gate was for. */
              try {
                if (p2VarSettle > 0) p2VarSettle--;
                if (p2VarCool > 0) p2VarCool--;
              } catch (eVc) { }
              if (p2VariantKeep < 0 && p2VarAuto && !p2NetArmAt && p2NetPlaceWarm <= 0) {
                /* DETECT a variant change and schedule the rebuild for the start of the next
                   tick. Writing the field alone does nothing -- the variant is read when the
                   entry's draw data is built -- and the rebuild drops and re-grants a draw entry,
                   which must not happen in the middle of writing this frame's transform. */
                try {
                  if (p2VarCool <= 0) {
                    /* ⚠ THEIR hat, not this player's. The variant selects which model parts
                       draw and the hat is variant 2, so comparing against the local player gave
                       the hat to the body that represents THEM whenever it was put on here. */
                    var pvM = tlU32(fplp, 0x4c) >>> 0;
                    if (p2NetPid !== null) {
                      var prV = p2NetPeer(p2NetPid);
                      var vidN = (prV && (prV.vid | 0)) ? (prV.vid | 0) : 0;
                      pvM = vidN ? (vidN >>> 0) : (tlU32(p2Follow, 0x4c) >>> 0);
                    }
                    if ((tlU32(p2Follow, 0x4c) >>> 0) !== pvM) p2VarPending = true;
                  }
                } catch (eVm) { }
              }
              /* hold the clone's render-entry variant: the entry is re-granted, so a one-shot
                 write would be wiped (the same reason the jump resolves its entry per frame) */
              if (p2VariantKeep >= 0) {
                try {
                  var ceV = p2EntryByDrawId(fg);
                  if (ceV && ptr(ceV).add(0x06).readU8() !== (p2VariantKeep & 0xff)) {
                    ptr(ceV).add(0x06).writeU8(p2VariantKeep & 0xff);
                    p2VariantN++;
                  }
                } catch (eV) { }
              }
              /* `p2 hatbits`: copy the player's instance mask onto the clone's entry so the
                 character draws the hat's two parts. Per frame -- the entry is re-granted. */
              if (p2HatBits) {
                try {
                  var peB = p2EntryByDrawId(tlU32(fplp, 4) >>> 0);
                  var ceB = p2EntryByDrawId(fg);
                  if (peB && ceB) {
                    var want = tlU32(ptr(peB), P2_INST_MASK) >>> 0;
                    var have = tlU32(ptr(ceB), P2_INST_MASK) >>> 0;
                    if (have !== want) {
                      if (p2HatBitsWas < 0) p2HatBitsWas = have;
                      ptr(ceB).add(P2_INST_MASK).writeU32(want);
                      p2HatBitsN++;
                    }
                  }
                } catch (eHB) { }
              }
              /* `p2 hatwatch` -- log the player's hat geom only when something CHANGES */
              if (p2HatWatchN > 0 && p2HatGeom) {
                p2HatWatchN--;
                try {
                  var hg = ptr(p2HatGeom);
                  var hOwn = tlU32(hg, 0x60) >>> 0;
                  var hEnt = p2EntryByDrawId(p2HatGeom);
                  var hLine = 'ctrl 0x' + (tlU32(hg, 0x3c) >>> 0).toString(16) +
                              ' draw ' + hg.add(0x58).readU16() +
                              ' dyn ' + hg.add(0x5a).readU16() +
                              ' parent 0x' + (tlU32(hg, 0x50) >>> 0).toString(16) +
                              ' prim ' + (tlU32(hg, 0x68) >>> 0) +
                              ' owner 0x' + hOwn.toString(16) +
                              (hOwn ? (' state 0x' + (tlU32(ptr(hOwn), 0x50) >>> 0).toString(16) +
                                       ' status ' + ptr(hOwn).add(0x0e).readU8()) : '') +
                              (hEnt ? (' ENTRY 0x' + hEnt.toString(16) + ' prim ' +
                                       (tlU32(ptr(hEnt), 0xa8) >>> 0)) : ' no-entry');
                  if (hLine !== p2HatLast) { p2HatLast = hLine; log('p2 hat: ' + hLine); }
                } catch (eHW) { }
              }
            }
          } catch (e) {
            /* ⚠ DO NOT DISABLE FOLLOWING. A single engine assert used to set p2Follow = null and
               end the feature for the session -- which is what "the clone stopped while taking on
               the hat" was: an int3 366ms after the hat attached. Count, name the step that threw,
               and carry on; only back off the step that keeps failing. */
            p2ErrN++;
            p2ErrAt[p2Where] = (p2ErrAt[p2Where] || 0) + 1;
            if (p2ErrN <= 5 || (p2ErrN % 200) === 0) {
              log('p2 follow: ' + p2Where + ' threw (' + p2ErrN + ' total) -- ' + e);
            }
            if (p2ErrAt[p2Where] === 60) {
              log('p2 follow: ' + p2Where + ' has thrown 60 times -- disabling just that step');
              if (p2Where === 'step(slot160)') p2StepOff = true;
              else if (p2Where.indexOf('sheath') === 0) p2SheathOn = false;
              else if (p2Where.indexOf('place') === 0) {
                /* the smoothing accumulator is the state most likely to be wedged (NaN is sticky
                   through +=), so clear it rather than abandoning placement */
                p2SmPos = null;
                log('p2 follow: smoothing accumulator reset after repeated place() failures');
              }
            }
          }
        }
        /* Other players' bodies: one slot-144 call each, on this thread, every frame. */
        mpActorStep(0x300000);              // ~3 MB a frame: done in a second or two, no stall
        if (mpDressQueue.length) {
          var dq = mpDressQueue; mpDressQueue = [];
          for (var di = 0; di < dq.length; di++) {
            try {
              var dz = ptr(dq[di].zg);
              if ((worldU32(dz, 0) >>> 0) !== 0x78adf4) continue;
              var dbg = ptr(worldU32(dz, 0x4));
              if (dbg.isNull()) continue;
              var had = worldU32(dbg, 0x68);
              dbg.add(0x68).writeU32(dq[di].prim);
              log('mp body: prim ' + had + ' -> ' + dq[di].prim + ' on ' + dz);
              /* AND STOP IT SWINGING, here. `peace on` used to be run by the worker after it
                 loaded the level -- but the console loads the level itself now, so that branch
                 never ran and the body kept attacking. A body being dressed is the moment that
                 cannot be missed. */
              if (!mpPeaced) {
                mpPeaced = 1;
                try {
                  if (tuneFind()) {
                    tuneAll.forEach(function (b) {
                      ptr(b + 0x108).writeFloat(99999.0);   // closecombat.fAttackInterval
                      ptr(b + 0x110).writeFloat(0.0);       // fAttackVariation
                    });
                    log('mp body: close combat switched off in ' + tuneAll.length + ' tuning block(s)');
                  } else {
                    log('mp body: could not find the tuning block, so it may still attack');
                  }
                } catch (e) { log('mp body: peace failed ' + e); }
              }
            } catch (e) { }
          }
        }
        if (mpActQueue.length) {
          var aq = mpActQueue; mpActQueue = [];
          for (var ai = 0; ai < aq.length; ai++) {
            try {
              var az = ptr(aq[ai].zg);
              if ((worldU32(az, 0) >>> 0) !== 0x78adf4) continue;   // freed since it was queued
              /* ⚠ SLOT 20, NOT 21. The prototype's table says slot 20 is ZGEOM::Activate(bool),
                 21 is MakeInactive() and 22 is MakeActive() -- all three taking no bool but 20.
                 This called 21 with a bool for BOTH show and hide, so "show" ran MakeInactive and
                 a body went out of sight whatever it was asked to do: "its very glitchy if it
                 displays or not it keeps flickering in and out". The slot counts prove the table
                 (Tools/test_vtable_slots.py). */
              /* Slot 20 ONLY. MakeActive (22) and MakeInactive (21) are very likely what
                 Activate(bool) calls internally -- running both could insert the geom into the
                 room or draw list twice, and a doubled list entry is a far worse bug than a
                 body that will not hide. ZSTDOBJ's table has the same three in the same places,
                 which is why `world clear` (hide only) worked on slot 21 all along. */
              var vta = ptr(worldU32(az, 0));
              new NativeFunction(vta.add(20 * 4).readPointer(), 'void',
                                 ['pointer', 'int'], 'thiscall')(az, aq[ai].on ? 1 : 0);
            } catch (e) { }
          }
        }
        if (mpAnimQueue.length) {
          /* ANIMATION CALLS ON A BODY, on the game thread. The slots come from the prototype's
             own vtables, which this build shares exactly: proto ZFFActor has 415 virtual slots and
             so does retail's table at 0x78adf4, proto ZFFPlayer 394 and retail 394, and slot 144
             is ZActor::MoveToMatPos -- the slot the beam above has been using all along. So a
             virtual needs no retail address at all: its pointer is read out of the object.

                 95  ZLNKOBJ::DisableAllAnimation()
                 96  ZFFActor::StopAllAnims(bool)
                100  ZActor::ActivateAnimSegment(Header*, int, float, float, float)
                358  ZActor::SetDisableIdleAnimation(bool)
                384  ZActor::GetAnimHeader(unsigned int) -> Header*
          */
          var nq = mpAnimQueue; mpAnimQueue = [];
          for (var ni = 0; ni < nq.length; ni++) {
            try {
              var nz = ptr(nq[ni].zg);
              if ((worldU32(nz, 0) >>> 0) !== 0x78adf4) continue;   // freed since it was queued
              var vt = ptr(worldU32(nz, 0));
              var job = nq[ni];
              if (job.what === 'still') {
                // its own animation, gone: the idle loop first, then whatever is already running
                new NativeFunction(vt.add(358 * 4).readPointer(), 'void',
                                   ['pointer', 'int'], 'thiscall')(nz, 1);
                new NativeFunction(vt.add(96 * 4).readPointer(), 'void',
                                   ['pointer', 'int'], 'thiscall')(nz, 1);
                mpAnimSaid[job.zg] = 'still';
              } else if (job.what === 'resume') {
                new NativeFunction(vt.add(358 * 4).readPointer(), 'void',
                                   ['pointer', 'int'], 'thiscall')(nz, 0);
                mpAnimSaid[job.zg] = 'resumed';
              } else if (job.what === 'redress') {
                var rbg = worldU32(nz, 4) >>> 0;
                if (rbg) {
                  var act = new NativeFunction(vt.add(20 * 4).readPointer(), 'void',
                                               ['pointer', 'int'], 'thiscall');
                  var was = worldU32(ptr(rbg), 0x68) >>> 0;
                  act(nz, 0);                              // out of the world
                  ptr(rbg).add(0x68).writeU32(job.idx);    // ... change the mesh ...
                  act(nz, 1);                              // ... and back in
                  mpAnimSaid[job.zg] = 'redressed ' + was + ' -> ' + job.idx;
                  log('multiplayer: body ' + job.zg + ' redressed ' + was + ' -> ' + job.idx +
                      ' (hidden for one frame so the mesh rebinds)');
                }
              } else if (job.what === 'pose') {
                /* POSE A BODY THAT HAS NO AI LEFT. Its script is off, so nothing is choosing an
                   animation any more -- find the body's FIRST real clip and loop it, which gives
                   the skeleton something to be. Without this a calmed body draws nothing but a
                   shadow. Which index is "idle" is unknown, so the first that exists is used and
                   reported; `bodyanim clip <n>` tries others. */
                var ghp = new NativeFunction(vt.add(384 * 4).readPointer(), 'pointer',
                                             ['pointer', 'uint'], 'thiscall');
                var apd = new NativeFunction(vt.add(100 * 4).readPointer(), 'pointer',
                                             ['pointer', 'pointer', 'int', 'float', 'float',
                                              'float'], 'thiscall');
                var found = -1, hh = null;
                for (var pi = 0; pi < 96; pi++) {
                  var cand = ghp(nz, pi);
                  if (!cand.isNull()) { found = pi; hh = cand; break; }
                }
                if (found >= 0) {
                  apd(nz, hh, 1, 0.0, 1.0, 0.0);
                  mpAnimSaid[job.zg] = 'posed with clip ' + found + ' (' + hh + ')';
                } else {
                  mpAnimSaid[job.zg] = 'no clip on this actor to pose with';
                }
                log('multiplayer: body ' + job.zg + ' ' + mpAnimSaid[job.zg]);
              } else if (job.what === 'clipprobe') {
                /* EVERY PLAUSIBLE SPELLING, READ-ONLY. GetAnimOffset (slot 383) takes a
                   const char* and returns an index; nothing here is played, so a wrong answer
                   costs a line of log rather than the game. */
                var base = String(job.name);
                var noLead = base.replace(/^\//, '');
                var variants = [base, noLead, 'anim:' + noLead, 'anim:' + base,
                                base.replace(/\//g, '\\'), noLead.replace(/\//g, '\\'),
                                base.toLowerCase(), noLead.toLowerCase(),
                                noLead.split('/').pop(), base + '\0'];
                var byName383 = new NativeFunction(vt.add(383 * 4).readPointer(), 'uint',
                                                   ['pointer', 'pointer'], 'thiscall');
                var out = [];
                for (var vi = 0; vi < variants.length; vi++) {
                  var sp = Memory.allocAnsiString(variants[vi]);
                  MP_KEEP.push(sp);
                  var got = -1;
                  try { got = byName383(nz, sp) >>> 0; } catch (e) { got = -1; }
                  out.push(JSON.stringify(variants[vi]) + '=' +
                           (got === 0xffffffff ? 'none' : got));
                }
                /* AND THE ROUND TRIP, which tells us whether the SLOTS are right at all.
                   382 is GetAnimOffset(Animation::Header*) and 384 is GetAnimHeader(index), so
                   384 -> 382 must return the index we started from. If it does, the table is
                   aligned and only the STRING form is wrong; if it does not, the animation slots
                   are not where the prototype puts them and no name would ever resolve.
                   Safe: 382 is handed a real Header* from 384, never a string. */
                try {
                  var gh382 = new NativeFunction(vt.add(382 * 4).readPointer(), 'uint',
                                                 ['pointer', 'pointer'], 'thiscall');
                  var gh384 = new NativeFunction(vt.add(384 * 4).readPointer(), 'pointer',
                                                 ['pointer', 'uint'], 'thiscall');
                  var rt2 = [];
                  [1, 5, 50].forEach(function (ix) {
                    var hh2 = null, back = -1;
                    try { hh2 = gh384(nz, ix); } catch (e) { }
                    if (hh2 && !hh2.isNull()) {
                      try { back = gh382(nz, hh2) >>> 0; } catch (e) { back = -1; }
                      rt2.push(ix + '->hdr ' + hh2 + '->' + back);
                    } else {
                      rt2.push(ix + '->no header');
                    }
                  });
                  out.push('roundtrip: ' + rt2.join(', '));
                } catch (e) { out.push('roundtrip failed: ' + e); }
                mpAnimSaid[job.zg] = out.join('  ');
                log('multiplayer: clip probe on ' + job.zg + ' -- ' + mpAnimSaid[job.zg]);
              } else if (job.what === 'clipname') {
                /* BY NAME, which is what makes the whole player repertoire reachable.
                       383  ZActor::GetAnimOffset(const char*) -> index
                       384  ZActor::GetAnimHeader(index)       -> Animation::Header*
                       100  ZActor::ActivateAnimSegment(header, loop, ...)
                   ⚠ 383, not 382: the two are overloads of one name and 382 takes a Header*, so
                   handing it a string makes it read a string as a struct. That mix-up, plus a set
                   of invented clip names, is why "the animation" never worked on this body. */
                var cn = Memory.allocAnsiString(String(job.name));
                MP_KEEP.push(cn);                       // must outlive the call
                var ci = 0;
                try {
                  ci = new NativeFunction(vt.add(383 * 4).readPointer(), 'uint',
                                          ['pointer', 'pointer'], 'thiscall')(nz, cn) >>> 0;
                } catch (e) { ci = 0; }
                if (!ci || ci === 0xffffffff) {
                  mpAnimSaid[job.zg] = 'no clip named ' + job.name + ' in this collection';
                } else {
                  var ch = new NativeFunction(vt.add(384 * 4).readPointer(), 'pointer',
                                              ['pointer', 'uint'], 'thiscall')(nz, ci);
                  if (ch.isNull()) {
                    mpAnimSaid[job.zg] = job.name + ' resolved to ' + ci + ' but has no header';
                  } else {
                    new NativeFunction(vt.add(100 * 4).readPointer(), 'pointer',
                                       ['pointer', 'pointer', 'int', 'float', 'float', 'float'],
                                       'thiscall')(nz, ch, job.loop ? 1 : 0, 0.0, 1.0, 0.0);
                    mpAnimSaid[job.zg] = job.name + ' -> index ' + ci + ', playing';
                  }
                }
                log('multiplayer: body ' + job.zg + ' ' + mpAnimSaid[job.zg]);
              } else if (job.what === 'clip') {
                /* Play one of the body's OWN clips by index. GetAnimHeader turns an index into a
                   clip; ActivateAnimSegment starts it. Both are the body's own vtable, so this
                   cannot be fed a clip the actor has no bones for. */
                var hdr = new NativeFunction(vt.add(384 * 4).readPointer(), 'pointer',
                                             ['pointer', 'uint'], 'thiscall')(nz, job.idx >>> 0);
                if (!hdr.isNull()) {
                  new NativeFunction(vt.add(100 * 4).readPointer(), 'pointer',
                                     ['pointer', 'pointer', 'int', 'float', 'float', 'float'],
                                     'thiscall')(nz, hdr, job.loop ? 1 : 0, 0.0, 1.0, 0.0);
                  mpAnimSaid[job.zg] = 'clip ' + job.idx + ' hdr ' + hdr;
                } else {
                  mpAnimSaid[job.zg] = 'clip ' + job.idx + ' is not in this actor';
                }
              }
            } catch (e) { mpAnimSaid[nq[ni].zg] = 'failed: ' + e; }
          }
        }
        mpSmoothTick();              // bodies glide to where their players are, every frame
        if (autoexecText !== null && !autoexecDone && ++autoexecTicks > 180) {   // ~3s of frames
          autoexecDone = true; autoexecRun(autoexecText);
        }
        posPendingTick();                                          // engine-driven teleport (SetPos)
        posForceTick();                                            // legacy raw-write path
        posWatchTick();                                            // catch an engine-driven teleport
        p2NetAutoTick();              // a peer in the session gets the clone as its body, by itself
        p2KeyWalkA();                 // one pass over the clip directory, 24 candidates a frame
        tmTick();                     // armed by `timestop on`: hold the time multiplier at 1.0
        worldScanTick();                                           // frame-incremental prop scan
        worldKeepTick();                                           // re-apply `world clear` as props stream in
        if (!S.bb || (!S.open && maxFps <= 0 && fpsOverlay <= 0 && posOverlay <= 0)) return;
        try {
          var rp = Memory.alloc(PS);
          if (S.getRT(dev, 0, rp) === 0) {
            var rt = rp.readPointer();
            if (!rt.isNull()) {
              if (rtIsFrame(rt)) {                        // the frame the window presents
                if (maxFps > 0) fpsPace();                               // FPS cap runs whether or not the console is open
                if (fpsOverlay > 0) {
                  fpsSample();                                           // measure BEFORE any pacing/draw work
                  if (ensureFont(dev)) fpsDraw();                        // font is lazily created on first use
                }
                if (posOverlay > 0 && ensureFont(dev)) posDraw();
                if (S.open) render(dev);
              }
              try { new NativeFunction(rt.readPointer().add(2 * PS).readPointer(), 'uint', ['pointer'])(rt); } catch (e) {} // Release GetRT ref
            }
          }
        } catch (e) { if (!S._rterr) { S._rterr = 1; log('RT err ' + e); } }
      },
    });
    S.hooked = true; log('EndScene hooked — internal overlay armed');
  }
  function hookD3D() {
    var d9 = Process.findModuleByName('d3d9.dll'); if (!d9) return false;
    var c9 = d9.findExportByName('Direct3DCreate9'); if (!c9) return false;
    Interceptor.attach(c9, {
      onLeave: function (ret) {
        if (ret.isNull()) return;
        var cdev = ret.readPointer().add(16 * PS).readPointer();   // IDirect3D9::CreateDevice
        Interceptor.attach(cdev, { onEnter: function (a) { this.ppDev = a[6]; }, onLeave: function () { try { var dev = this.ppDev.readPointer(); if (!dev.isNull()) hookEndScene(dev); } catch (e) {} } });
      },
    });
    return true;
  }

  function tryHook() { var a = hookDInput(), b = hookD3D(); return a && b; }
  if (!tryHook()) { var n = 0, t = setInterval(function () { if (tryHook() || ++n > 600) clearInterval(t); }, 50); }

  /* ---------- input via GetAsyncKeyState (independent of the blocked DI keyboard) ---------- */
  var prev = {};
  function edge(vk) { S.poll = true; var raw = GetAsyncKey(vk); S.poll = false; var d = (raw & 0x8000) !== 0; var w = !!prev[vk]; prev[vk] = d; return d && !w; }
  function keyDown(vk) { S.poll = true; var r = GetAsyncKey(vk); S.poll = false; return (r & 0x8000) !== 0; }
  // Auto-repeat: true on initial press, then repeats every ~40ms after a 400ms hold (like a text field).
  var heldT = {}, lastRep = {};
  function repeat(vk) {
    if (!keyDown(vk)) { heldT[vk] = 0; return false; }
    var now = Date.now();
    if (!heldT[vk]) { heldT[vk] = now; lastRep[vk] = now; return true; }
    if (now - heldT[vk] < 400) return false;
    if (now - lastRep[vk] >= 40) { lastRep[vk] = now; return true; }
    return false;
  }
  function setOpen(v) { S.open = v; if (v) { S.kbdFlush = 6; S.selA = null; S.selB = null; S.scroll = 0; heldT[0x43] = Date.now(); } log(v ? 'OPEN' : 'closed'); }

  /* WRAP TO THE PANEL -- CONSOLE_WRAPS_LONG_LINES.

     A line is drawn at x=24 with DT_NOCLIP into a rect 4000 wide, so it does not wrap and does not
     clip: whatever does not fit is painted past the right edge of the window and lost. `bodyanim
     scan` prints ~199 indices on one line and in a 1280x720 window the author could read "up too 62".

     Splitting here rather than at draw time keeps scrolling, selection and copy working -- those
     map a click to a line index and a character column, which a render-time wrap would make
     meaningless. Breaks on a space when there is one, so a list of numbers or a sentence splits
     between items rather than mid-token.
     ⚠ The width is the one in force when the line is PUSHED. A window resized afterwards re-lays
     the panel but does not re-wrap old lines; new output uses the new width. */
  function wrapWidth() {
    var cw = S.charW > 0 ? S.charW : Math.max(5, Math.floor(S.sh / 56 * 0.5));
    return Math.max(24, Math.floor((S.sw - 48) / cw));
  }
  function pushLine(t) {
    t = (t === undefined || t === null) ? '' : String(t);
    var w = wrapWidth(), parts = [];
    while (t.length > w) {
      var cut = t.lastIndexOf(' ', w);
      if (cut < Math.floor(w * 0.5)) cut = w;          // no sensible space: hard break
      parts.push(t.slice(0, cut));
      t = t.slice(cut).replace(/^ +/, '');
      if (parts.length > 40) break;                    // a runaway line is not worth 1000 entries
    }
    parts.push(t);
    for (var i = 0; i < parts.length; i++) {
      S.lines.push(parts[i]);
      if (S.lines.length > 200) S.lines.shift();
    }
    S.scroll = 0;
  }
  // Run a typed line: split on ';' and execute in order. A `wait <sec>` element delays the REST of
  // the chain (real timer) so `wait` works outside binds too, e.g. `pov 800 ; wait 0.5 ; fov 120`.
  function runSequence(cmds, i) {
    for (i = i || 0; i < cmds.length; i++) {
      var c = cmds[i].trim();
      if (!c) continue;
      var wm = c.match(/^wait\s+([\d.]+)$/i);
      if (wm) {
        var rest = cmds.slice(i + 1);
        setTimeout(function () { runSequence(rest, 0); }, Math.max(0, Math.round(parseFloat(wm[1]) * 1000)));
        return;
      }
      // A withheld command is answered the way an unknown one is: this is the user-typed path.
      if (withheld(c.split(/\s+/)[0])) {
        pushLine('] ' + c);
        pushLine('unknown command: ' + c.split(/\s+/)[0] + '  (try `help`)');
        continue;
      }
      runCommand(c);
    }
  }
  /* ⚠ RE-ENTRANCY GUARD. The variant mirror runs inside the render tick and calls runCommand
     ('p2 draw' / 'p2 attach fresh'). `p2 go` also runs commands in sequence, and starts the tick
     partway through (at `p2 follow`) -- so a rebuild could re-enter the dispatcher while `p2 go`
     was still running, which is the most likely cause of `p2 go` crashing intermittently. */
  var p2CmdBusy = 0;
  function runCommand(raw) {
    p2CmdBusy++;
    try { return runCommandInner(raw); } finally { p2CmdBusy--; }
  }
  function runCommandInner(raw) {
    pushLine('] ' + raw);
    var cmd = raw.trim();
    if (!cmd) return;
    var name = cmd.split(/\s+/)[0].toLowerCase();
    /* ⚠ THE WHOLE NAME, not the first word. Custom levels have spaces in their names
       ("custom claude level"), and taking split()[1] turned that into "custom", which the loader
       then reported as "not in the game folder" -- a parser bug that reads like a missing level. */
    var arg = cmd.split(/\s+/).slice(1).join(' ').trim() || undefined;
    if (name === 'clear' || name === 'cls') { S.lines = []; S.selA = null; S.selB = null; return; }
    if (name === 'servers' || name === 'server') {
      showServers(cmd.split(/\s+/).slice(1).join(' '));
      return;
    }
    if (name === 'join') {
      if (!globalThis.__mpJoin) { pushLine('join: this copy was started without multiplayer.'); return; }
      var n = parseInt(arg, 10);
      if (!n) { pushLine('usage: join <n>   (type `servers` for the list)'); return; }
      var picked = globalThis.__mpJoin(n);
      if (!picked) { pushLine('join: there is no server ' + n + ' -- type `servers`'); return; }
      pushLine('join: ' + picked.name + ' (' + picked.host + ':' + picked.port + ')' +
               (picked.level ? ' -- loading ' + picked.level : ''));
      return;
    }
    if (name === 'load') {
      var lv = (arg || '').toLowerCase().replace(/[^a-z0-9]/g, '');
      if (!lv) { pushLine('usage: load <level>  (e.g. load c08, load grassyhills, load menu)'); return; }
      var li = LEVEL_MAP[lv];
      if (!li) {
        /* Not a shipped level -- try it as a CUSTOM one made with Tools/make_custom_level.py.
           The scene table at 0x8332c4 is 23 pointers to path strings; slot 22 is the C02_Demo scene,
           referenced by the exe but never shipped, so it is free. We point it at our own string,
           which makes one slot serve unlimited custom levels. (Proven in game: a repointed slot
           loaded and drew its level.)
           The directory is the first 3 alphanumerics of the name, uppercased -- it MUST be 3 chars
           because a level references "Locations/C02/" 754 times inside binary blobs, so the mint
           tool rewrites that byte-for-byte and the length has to match. Same rule both sides means
           no manifest to keep in sync. */
        if (!customLoadByName((arg || '').trim())) return;
        return;
      }
      pushLine('loading ' + lv + ' ...'); pendingLoad = li; lastLoaded = li; setOpen(false); return;
    }
    if (name === 'bow') {
      // Forgiving syntax: the word "accuracy" is optional everywhere.
      //   bow <deg> | bow scope|noscope|enemy <deg> | bow arrows <n> | bow all|player|off|show|debug
      var tk = cmd.split(/\s+/).slice(1).filter(function (t) { return t && t.toLowerCase() !== 'accuracy'; });
      var a3 = (tk[0] || '').toLowerCase(), a4 = tk[1];
      if (!bowInstall()) { pushLine('bow: hook failed (load a level first?)'); return; }
      function bowShow() {
        pushLine('bow  scope ' + bowSpread.scope + '   noscope ' + bowSpread.noscope + '   enemy ' + bowSpread.enemy + '   arrows/shot ' + bowArrows + '   speed ' + bowSpeed + 'x   spread=' + (bowUseNative ? 'native' : 'manual'));
        pushLine('  arrows seen — player ' + bowPlayerArrows + ', enemy ' + bowEnemyArrows + ' | volleys fired ' + bowVolleys + (bowSpread.all ? ' | force-all ON' : ''));
      }
      if (a3 === '' || a3 === 'show') { bowShow(); return; }
      if (a3 === 'off' || a3 === 'reset') { bowSpread.scope = 0; bowSpread.noscope = 0; bowSpread.enemy = 0; bowArrows = 1; bowSpeed = 1; bowSpread.all = false; pushLine('bow: back to vanilla'); return; }
      if (a3 === 'debug') { bowDebug = 6; pushLine('bow: logging the next 6 arrow fires to the log'); return; }
      if (a3 === 'all') { bowSpread.all = true; pushLine('bow: force-applying to every archer (ignores the owner test)'); return; }
      if (a3 === 'player') { bowSpread.all = false; pushLine('bow: player arrows only (owner test)'); return; }
      if (a3 === 'native' || a3 === 'manual') {
        bowUseNative = (a3 === 'native');
        pushLine('bow spread mode = ' + (bowUseNative ? "NATIVE (engine's own cone — same maths the samurai use)" : 'manual (my cone)'));
        return;
      }
      if (a3 === 'speed') {
        var sp = parseFloat(a4);
        if (!isFinite(sp) || sp < 0.1 || sp > 10) { pushLine('usage: bow speed <0.1-10>   (1 = normal; arrows fly straight at constant speed)'); return; }
        bowSpeed = sp;
        pushLine('bow speed = ' + sp + 'x' + (sp === 1 ? ' (normal)' : ''));
        return;
      }
      if (a3 === 'arrows') {
        var na = parseInt(a4, 10);
        if (!(na >= 1 && na <= 10)) { pushLine('usage: bow arrows <1-10>'); return; }
        bowArrows = na;
        pushLine('bow arrows = ' + na + (na === 1 ? ' (single shot)' : ' per shot, each with its own random cone'));
        if (na > 1 && bowSpread.scope === 0 && bowSpread.noscope === 0) pushLine('  tip: also set `bow 4` so the volley spreads');
        return;
      }
      if (a3 === 'scope' || a3 === 'noscope' || a3 === 'enemy') {
        var v = parseFloat(a4);
        if (!isFinite(v) || v < 0 || v > 45) { pushLine('usage: bow ' + a3 + ' <0-45 degrees>'); return; }
        bowSpread[a3] = v;
        pushLine('bow ' + a3 + ' = ' + v + ' deg' + (v === 0 ? ' (perfect aim)' : ''));
        return;
      }
      var vv = parseFloat(a3);
      if (!isFinite(vv) || vv < 0 || vv > 45) {
        pushLine('usage: bow <0-45>            both player shots');
        pushLine('       bow scope <0-45>     aimed shots      bow noscope <0-45>  quick shots');
        pushLine('       bow enemy <0-45>     enemy archers    bow arrows <1-10>   arrows per shot');
        pushLine('       bow speed <0.1-10>   arrow flight speed   bow native|manual  spread mode');
        pushLine('       bow show | off | player | all | debug');
        return;
      }
      bowSpread.scope = vv; bowSpread.noscope = vv;
      pushLine('bow accuracy = ' + vv + ' deg cone (scope + noscope)' + (vv === 0 ? ' — vanilla' : ''));
      return;
    }
    if (name === 'lod') {
      var lw = cmd.split(/\s+/).slice(1);
      var la = (lw[0] || '').toLowerCase();
      if (la === 'off') { lodForce = -1; pushLine('lod: back to the game choice'); return; }
      if (la === 'best') {
        if (!lodInstall()) { pushLine('lod: could not hook CalcLODMask'); return; }
        lodForce = -2; lodHits = [0, 0];
        pushLine('lod: forcing each object to its OWN highest detail level (lod off to undo)');
        return;
      }
      if (la === 'sample') {
        if (!lodInstall()) { pushLine('lod: could not hook CalcLODMask'); return; }
        lodForce = -1; lodSeen = {};
        pushLine('sampling the masks the game writes... move around, then `lod sample` again');
        var nseen = 0; for (var sk in lodSeen) nseen++;
        return;
      }
      if (la === 'seen') {
        var rows = [];
        for (var k2 in lodSeen) rows.push([parseInt(k2, 10), lodSeen[k2]]);
        rows.sort(function (a, b) { return b[1] - a[1]; });
        pushLine('LOD masks the game writes (value = count):');
        for (var r2 = 0; r2 < Math.min(rows.length, 10); r2++) {
          pushLine('   ' + rows[r2][0] + '  (0x' + rows[r2][0].toString(16) + ')  x' + rows[r2][1]);
        }
        if (!rows.length) pushLine('   nothing sampled yet - run `lod sample` first');
        return;
      }
      if (la === '') {
        pushLine('lod: force=' + (lodForce < 0 ? 'off' : lodForce)
                 + '   props/plants(0x4725c0)=' + lodHits[0]
                 + '   characters(0x4748d0)=' + lodHits[1]
                 + (lodHooked ? '' : '   NOT HOOKED'));
        pushLine('usage: lod best (recommended) | lod sample | lod seen | lod <mask> | lod off');
        return;
      }
      var lv = parseInt(la, 10);
      if (isNaN(lv)) { pushLine('usage: lod <number> | lod off'); return; }
      // ⚠ Writing a non-zero value here only REMOVES geometry. Sampling showed the game writes 0
      // every time (178304/178304), i.e. the field is a filter meaning "no restriction", and the
      // function's own maths is dot-products against a plane constant -- portal/clip visibility,
      // not mesh LOD. Forcing values made buildings and terrain vanish. Kept for experiments only.
      pushLine('WARNING: this only ever REMOVES geometry - the game writes 0 here always.');
      pushLine('  it is a visibility filter, not mesh LOD. `lod off` to undo.');
      if (!lodInstall()) { pushLine('lod: could not hook CalcLODMask'); return; }
      lodForce = lv; lodHits = [0, 0];
      pushLine('lod: forcing mask ' + lv + ' on every object (lod off to undo)');
      return;
    }
    if (name === 'quality' || name === 'qualitysettings') {
      var qw = cmd.split(/\s+/).slice(1).map(function (x) { return x.toLowerCase(); });
      if (name === 'quality' && qw[0] !== 'settings') { pushLine('usage: quality settings on|off|reset'); return; }
      var qact = (name === 'quality') ? (qw[1] || '') : (qw[0] || '');
      if (qact === 'on') {
        qsOpen = true; qsApply();
        pushLine('quality settings: ON' + (plOpen ? ' (second column - shading is open)' : ''));
      } else if (qact === 'off') {
        qsOpen = false; qsApply(); pushLine('quality settings: OFF - level values restored');
      } else if (qact === 'reset') {
        qsReset(); qsApply(); pushLine('quality settings: back to the level defaults');
      } else {
        pushLine('usage: quality settings on|off|reset');
      }
      return;
    }
    if (name === 'shading' || name === 'entity' || name === 'entitylighting') {
      // `shading on|off|...`. The old `entity lighting ...` form still works as an alias -- the
      // panel outgrew "entity" once it gained world, water and emissive sliders.
      var pw = cmd.split(/\s+/).slice(1).map(function (x) { return x.toLowerCase(); });
      if (name === 'entity' && pw[0] !== 'lighting') { pushLine('usage: shading on|off'); return; }
      var act = (name === 'entity') ? (pw[1] || '') : (pw[0] || '');
      if (act === 'on') {
        plOpen = true; plApply(); plSaveOpen();
        pushLine('shading: ON - drag the bars (open the console with C to reach them)');
        pushLine('  Specular spread is the one that softens the "polygon shaped" highlight.');
      } else if (act === 'off') {
        plOpen = false; plApply(); plSaveOpen();
        pushLine('shading: OFF - the level values are restored');
      } else if (act === 'save') {
        var pnm = (name === 'entity' ? pw.slice(2) : pw.slice(1)).join(' ').trim();
        if (!pnm) { pushLine('usage: shading save <name>'); return; }
        plOpen = true;
        if (plPresets[pnm]) { pushLine('a preset called "' + pnm + '" already exists'); return; }
        plSaveCurrent(pnm); plApply();
        pushLine('saved preset "' + pnm + '" - it appears in the launcher SHADERS tab');
      } else if (act === 'delete' || act === 'remove') {
        var dnm = (name === 'entity' ? pw.slice(2) : pw.slice(1)).join(' ').trim();
        if (!plPresets[dnm]) { pushLine('no preset called "' + dnm + '"'); return; }
        delete plPresets[dnm];
        if (plActive === dnm) { plActive = null; plReset(); plApply(); }
        plSavePresets();
        pushLine('deleted preset "' + dnm + '"');
      } else if (act === 'list') {
        var ns = plPresetNames();
        pushLine('presets (' + ns.length + '):  reset' + (plActive === null ? '  <- active' : ''));
        for (var li = 0; li < ns.length; li++) {
          pushLine('  ' + ns[li] + (plActive === ns[li] ? '  <- active' : ''));
        }
      } else if (act === 'probe') {
        var where = (name === 'entity' ? pw[2] : pw[1]) || '';
        if (where === 'cull') { runCommand('shading cull'); return; }   // `probe cull` == `cull`
        if (where === 'world') {
          var filt = (name === 'entity' ? pw[3] : pw[2]) || '';
          ltProbeFilter = filt ? filt.toLowerCase() : null;
          ltProbeWorld = 6; ltProbedW = {};
          pushLine('probing the next 6 WORLD shaders'
                   + (ltProbeFilter ? ' declaring "' + ltProbeFilter + '"' : '')
                   + ' (values read AT the draw)');
        } else {
          ltProbe = 6; ltProbed = {};
          pushLine('probing the next 6 character shaders (values read AT the draw)');
        }
        return;
      } else if (act === 'dump') {
        var dh = pw[(name === 'entity' ? 2 : 1)] || '';
        var code = ltPsCode[dh];
        if (!code) {
          var have = 0; for (var dk in ltPsCode) have++;
          pushLine('no bytecode for ' + dh + '   (have ' + have + ' shaders)');
          pushLine('usage: shading dump <PS handle from `shading additive`>');
          return;
        }
        var arr = new Uint8Array(code), hex = '';
        for (var hi = 0; hi < arr.length; hi++) hex += ('0' + arr[hi].toString(16)).slice(-2);
        send({ type: 'dc_save', key: 'fxdump_' + dh, value: hex });
        pushLine('dumped ' + arr.length + ' bytes of ' + dh + ' to globalUserSaveFile');
        return;
      } else if (act === 'additive' || act === 'blend') {
        ltFxProbe = 8; ltFxSeen = {};
        pushLine('looking for ADDITIVE draws (fire/glow) - stand at the campfire...');
        return;
      } else if (act === 'effects' || act === 'effect' || act === 'fx') {
        var earg = pw[(name === 'entity' ? 2 : 1)] || '';
        if (earg === 'patch' || earg === 'pach' || earg === 'ptach') {
          var pf = parseFloat(pw[(name === 'entity' ? 3 : 2)]);
          if (isNaN(pf)) {
            pushLine('effect bytecode patch x' + ltFxPatch + '   patched ' + ltFxPatched + ' shaders');
            pushLine('usage: shading effects patch <factor>  then RELOAD the level');
          } else {
            ltFxPatch = Math.max(0.1, Math.min(16, pf)); ltFxPatched = 0;
            send({ type: 'dc_save', key: 'effect_boost', value: ltFxPatch });
            pushLine('effect bytecode patch x' + ltFxPatch + ' saved.');
            pushLine('  RESTART THE GAME to apply -- the engine creates each shader ONCE and caches');
            pushLine('  it, so a level reload reuses the existing ones and cannot be patched.');
          }
          return;
        }
        var ev = parseFloat(earg);
        if (isNaN(ev)) {
          pushLine('effect glow x' + ltEffectBoost + '   applied to ' + ltEffectHits + ' draws');
          var ne = 0; for (var ek in ltEffectDefs) ne++;
          pushLine('  effect shaders seen: ' + ne + '   usage: shading effects <factor>');
        } else {
          ltEffectBoost = Math.max(0, Math.min(8, ev)); ltEffectHits = 0;
          pushLine('effect glow (fire/smoke/trails) x' + ltEffectBoost + '  -- `shading effects 1` to reset');
        }
        return;
      } else if (act === 'alpha') {
        var araw = pw[(name === 'entity' ? 2 : 1)] || '';
        if (araw === 'off') { ltAlphaRef = -1; pushLine('grass alpha test: back to the game value'); return; }
        if (araw === 'none') { ltAlphaRef = -2; pushLine('grass alpha test DISABLED for scatter draws'); return; }
        var av = parseInt(araw, 10);
        if (isNaN(av)) {
          pushLine('grass alpha test: AlphaRef=' + (ltAlphaRefSeen < 0 ? '(not seen yet)' : ltAlphaRefSeen)
                   + '  testEnabled=' + (ltAlphaTestSeen < 0 ? '?' : ltAlphaTestSeen)
                   + '  override=' + (ltAlphaRef === -2 ? 'test OFF' : (ltAlphaRef < 0 ? 'none' : ltAlphaRef)));
          pushLine('usage: shading alpha <0-255> | shading alpha none (disable test) | shading alpha off');
        } else {
          ltAlphaRef = Math.max(0, Math.min(255, av));
          pushLine('grass alpha test forced to ' + ltAlphaRef + ' (was ' + ltAlphaRefSeen + ')');
        }
        return;
      } else if (act === 'cull') {
        if (ltCullN > 0) {
          if (ltCullCount === 0) {
            pushLine('no scatter draws were sampled - NO DATA, not a result.');
            pushLine('  make sure grass is on screen while measuring.');
          } else {
            pushLine('furthest drawn grass: ' + ltCullMax.toFixed(0) + ' units over '
                     + ltCullCount + ' draws  (ScatterFadeFarStart is 8000)');
            pushLine(ltCullMax < 7000
              ? '  -> geometry stops well before the fade threshold: a CPU-side cull decides this'
              : '  -> grass reaches the fade threshold, so the shader value is what cuts it');
          }
          ltCullN = 0;
        } else {
          ltCullN = 1; ltCullMax = 0; ltCullCount = 0;
          pushLine('measuring... look toward distant grass, then run `shading probe cull` again');
        }
        return;
      } else if (act === 'all') {
        plPlayerOnly = false; pushLine('shading: applying to ALL characters');
      } else if (act === 'only' || act === 'playeronly') {
        plPlayerOnly = true; pushLine('shading: applying to the nearest character (the player)');
      } else if (act === 'reset') {
        plReset(); plApply(); pushLine('shading: back to the level defaults');
      } else {
        pushLine('usage: shading on|off|reset|all|only|save <name>|delete <name>|list|probe [world]');
      }
      return;
    }
    if (name === 'light') {
      // light                                  -> show the character shader's named light constants
      // light <name> <slot> <r> <g> <b> <a>    -> override one register of that named constant
      // light off [name]                       -> drop overrides
      var lt = cmd.split(/\s+/).slice(1);
      var sub = (lt[0] || '').toLowerCase();
      if (!sub || sub === 'show') { ltShow(); return; }
      if (sub === 'all') { ltShowAll(); return; }
      if (sub === 'probe') {
        ltProbe = 6; ltProbed = {};
        pushLine('probing lighting constants on the next 6 character shaders (values read AT the draw)...');
        return;
      }
      if (sub === 'off' || sub === 'reset') {
        // Queue the ORIGINAL values for replay -- dropping the override alone leaves our value in
        // the (cached) constant register, which is why this used to appear to do nothing.
        var restored = 0;
        for (var ok in ltOrig) {
          if (lt[1] && ok.split('@')[0] !== lt[1]) continue;
          ltRestore[ok] = { v: ltOrig[ok], frames: 600 };
          delete ltOrig[ok];
          restored++;
        }
        if (lt[1]) delete ltOverride[lt[1]]; else ltOverride = {};
        pushLine('light: ' + (lt[1] || 'all') + ' restored (' + restored + ' register(s) put back)');
        return;
      }
      var nm = lt[0];
      // Accept ANY constant this shader actually declares (checked against the live CTAB), not just
      // a predicted list — but never v4Bones, which is the skinning palette.
      if (nm === 'v4Bones') { pushLine('light: refusing - v4Bones is the skinning palette'); return; }
      // Validate against EVERY captured shader, not just the last-drawn one. The last draw before
      // you type is usually a shadow/overlay pass, so gating on it rejected names that genuinely
      // exist on the variant that draws the character. Application is still per-shader in the draw
      // hook, so a name is only ever written where that shader's own CTAB declares it.
      var known = false, avail = {};
      for (var hv in ltShaders) { for (var n1 in ltShaders[hv]) { if (n1 !== 'v4Bones') avail[n1] = 1; if (n1 === nm) known = true; } }
      for (var hp in ltPShaders) { for (var n2 in ltPShaders[hp]) { avail[n2] = 1; if (n2 === nm) known = true; } }
      if (!known) {
        pushLine('no character shader declares "' + nm + '".');
        var list = []; for (var a in avail) list.push(a);
        pushLine('available: ' + (list.sort().join(' ') || '(none seen yet - get a character on screen)'));
        return;
      }
      // `light <name>` with no numbers = DUMP every register of that constant, so slot meanings can
      // be read off the live values instead of guessed one write at a time.
      if (lt.length === 1) {
        ltSnapWant = nm;
        pushLine('sampling ' + nm + ' at the next draw that uses it...');
        return;
      }
      var slot = parseInt(lt[1], 10);
      var v = [parseFloat(lt[2]), parseFloat(lt[3]), parseFloat(lt[4]), parseFloat(lt[5])];
      if (isNaN(slot) || v.some(function (x) { return isNaN(x); })) {
        pushLine('usage: light ' + nm + ' <slot> <r> <g> <b> <a>   (e.g. light ' + nm + ' 0 0.3 0.3 0.35 1)');
        return;
      }
      ltOverride[nm] = { slot: slot, v: v };
      pushLine('light: ' + nm + '[' + slot + '] = [' + v.join(' ') + ']   (light off to undo)');
      return;
    }
    if (name === 'matprobe') {
      var ma3 = (arg || '').toLowerCase();
      if (ma3 === 'start' || ma3 === 'on') { mpActive = true; mpBudget = 40; mpHits = {}; mpTexDims = {};
        mpSeenCallsites = {}; mpCallsiteBudget = 12; mpWrapSeen = {}; mpWrapBudget = 12;
        pushLine('matprobe: ON — walk near a sword-drawing enemy, then near the table/backpack, then run `matprobe show`'); return; }
      if (ma3 === 'stop' || ma3 === 'off') { mpActive = false; pushLine('matprobe: stopped'); return; }
      if (ma3 === 'reset') { mpHits = {}; mpTexDims = {}; pushLine('matprobe: cleared'); return; }
      if (ma3 === 'show' || ma3 === '') { mpSummary().forEach(function (l) { pushLine(l); }); return; }
      if (ma3 === 'find') {
        var sig = (cmd.split(/\s+/)[2] || '') + ',' + (cmd.split(/\s+/)[3] || '');
        mpFind(sig).forEach(function (l) { pushLine(l); }); return;
      }
      pushLine('usage: matprobe start | show | find <nv> <pc> | reset | stop'); return;
    }
    if (name === 'glow') {
      var gp = cmd.split(/\s+/), g1 = (gp[1] || '').toLowerCase(), g2 = (gp[2] || '').toLowerCase();
      function setFlag(cur, word) { return word === 'on' ? false : word === 'off' ? true : !cur; }  // hide flag; plain = toggle
      function sigOf(a, b) { var s = (a || '').indexOf(',') >= 0 ? a : (b ? a + ',' + b : ''); return /^(\d+|dp|dip),(\d+|\*)$/.test(s) ? s : null; }
      if (g1 === 'sword') {
        if (g2 === 'add') { var s = sigOf(gp[3], gp[4]); if (!s) { pushLine('usage: glow sword add <nv,pc | dp,pc>'); return; }
          glowSwordSet[s] = 1; glowSwordHide = true; pushLine('glow sword: suppressing ' + Object.keys(glowSwordSet).join(' ')); return; }
        glowSwordHide = setFlag(glowSwordHide, g2);
        pushLine('glow sword: ' + (glowSwordHide ? 'OFF (no glow while swinging)' : 'ON (glows while swinging - vanilla)')); return;
      }
      if (g1 === 'swing') {
        if (g2 === 'add') { var s2 = sigOf(gp[3], gp[4]); if (!s2) { pushLine('usage: glow swing add <nv,pc | dp,pc>'); return; }
          glowSwingSet[s2] = 1; glowSwingHide = true; pushLine('glow swing: hiding ' + Object.keys(glowSwingSet).join(' ')); return; }
        if (g2 === 'clear') { glowSwingSet = {}; pushLine('glow swing: signature set cleared'); return; }
        glowSwingHide = setFlag(glowSwingHide, g2);
        pushLine('glow swing: ' + (glowSwingHide ? 'OFF (trail/swipe hidden: ' + (Object.keys(glowSwingSet).join(' ') || 'none set') + ')' : 'ON (normal)')); return;
      }
      if (g1 === 'reset' || g1 === 'restore' || g1 === 'on') { glowSwordHide = false; glowSwingHide = glowAllHide = glowScan = false; pushLine('glow: reset to defaults (sword glow ON, trail shown)'); return; }
      if (g1 === 'all') { glowAllHide = true; pushLine('glow: ALL additive hidden (test — magic/fire vanish too; `glow on` restores)'); return; }
      if (g1 === 'scan') { glowScan = true; glowHist = {}; glowBase = {};
        pushLine('glow scan: stand STILL ~2s, then `glow base`, SWING, then `glow show`'); return; }
      if (g1 === 'base') { glowBase = {}; for (var k in glowHist) glowBase[k] = 1;
        pushLine('glow: baseline = ' + Object.keys(glowBase).length + ' idle sigs. Now SWING, then `glow show`.'); return; }
      if (g1 === 'show') {
        glowScan = false;
        var neu = Object.keys(glowHist).filter(function (s) { return !glowBase[s]; }).sort(function (a, b) { return glowHist[b] - glowHist[a]; });
        if (!neu.length) { pushLine('glow: nothing new since baseline'); return; }
        pushLine('glow: swing-only additive draws (sig x seen):'); log('glow show:');
        neu.slice(0, 14).forEach(function (s) { pushLine('   ' + s + '  x' + glowHist[s]); log('glow show:   ' + s + ' x' + glowHist[s]); });
        pushLine('assign: glow swing add <sig>   or   glow sword add <sig>'); return;
      }
      if (g1 === '' || g1 === 'status') {
        pushLine('glow sword: ' + (glowSwordHide ? 'OFF (no swing glow)' : 'ON (vanilla swing glow)') + '  set=[' + (Object.keys(glowSwordSet).join(' ') || 'EMPTY') + ']');
        pushLine('glow swing: ' + (glowSwingHide ? 'OFF' : 'ON') + '  set=[' + (Object.keys(glowSwingSet).join(' ') || 'EMPTY') + ']');
        pushLine('all-additive hidden: ' + glowAllHide + '   (sig wildcards: dp,* = all non-indexed additive, dip,* = all indexed additive)'); return;
      }
      pushLine('usage: glow sword [on|off] | glow swing [on|off] | glow scan->base->show | glow sword|swing add <sig> | glow all | glow on');
      pushLine('  glow sword = the blade\'s own glow · glow swing = the trail that follows the sword · sig = nv,pc or dp,pc'); return;
    }
    if (name === 'player') {
      var pw = cmd.split(/\s+/).slice(1).map(function (x) { return x.toLowerCase(); });
      if (pw[0] !== 'position' && pw[0] !== 'pos') {
        pushLine('usage: player position on|off|scan|show|tp|nudge|save|goto|marks|forget'); return;
      }
      var pact = pw[1] || 'show';
      if (pact === 'on')  { posOverlay = 1; send({ type: 'dc_save', key: 'player_pos_overlay', value: true });
        pushLine('player position: ON (bottom-right' + (POS_OFF === null ? ' — run `player position scan` to find the offset first)' : ')')); return; }
      if (pact === 'off' && !pw[2]) { posOverlay = 0; send({ type: 'dc_save', key: 'player_pos_overlay', value: false });
        pushLine('player position: OFF'); return; }
      if (pact === 'off' && pw[2]) {                      // `player position off 0x1a4` = pick an offset by hand
        var o = parseInt(pw[2], pw[2].indexOf('0x') === 0 ? 16 : 10);
        if (!isFinite(o) || o < 4) { pushLine('usage: player position off 0x<offset>'); return; }
        POS_OFF = o; send({ type: 'dc_save', key: 'player_pos_off', value: o });
        pushLine('using offset +0x' + o.toString(16)); return;
      }
      if (pact === 'scan') { posScan(); return; }
      if (pact === 'api' || pact === 'slot') {
        var sl = parseInt(pw[2], 10);
        if (!isFinite(sl) || sl < 30 || sl > 45) {
          pushLine('usage: player position api <slot>   36=SetPos(v) 37=SetMatPos(m,v) 38=SetWorldPosition(v) 39=SetRootTM(m,v)');
          pushLine('currently using slot ' + ZGEOM_SETPOS_SLOT); return;
        }
        ZGEOM_SETPOS_SLOT = sl; posSetPosFn = null;
        send({ type: 'dc_save', key: 'player_pos_slot', value: sl });
        pushLine('teleport will call ZGEOM vtable slot ' + sl); return;
      }
      if (pact === 'self') { POS_VIA = null; POS_OFF = 0x458;
        send({ type: 'dc_save', key: 'player_pos_via', value: null });
        send({ type: 'dc_save', key: 'player_pos_off', value: 0x458 });
        pushLine('reading player+0x458 directly again'); return; }
      if (pact === 'source' || pact === 'src') { posFindSource(); return; }
      if (pact === 'watch') {
        if (POS_OFF === null) { pushLine('need the position offset first'); return; }
        posWatchMin = parseFloat(pw[2] || '300') || 300;
        posWatch = 1; posWatchPrev = null; posWatchLast = null;
        pushLine('watching for a teleport (jump > ' + posWatchMin + ' units in one frame).');
        pushLine('now trigger the cutscene / quest gate — it captures once, automatically.');
        return;
      }
      if (pact === 'usesrc') {
        var vp = parseInt(pw[2], (pw[2] || '').indexOf('0x') === 0 ? 16 : 10);
        var vf = parseInt(pw[3], (pw[3] || '').indexOf('0x') === 0 ? 16 : 10);
        if (!isFinite(vp) || !isFinite(vf)) { pushLine('usage: player position usesrc <ptrOffset> <fieldOffset>'); return; }
        POS_VIA = vp; POS_OFF = vf;
        send({ type: 'dc_save', key: 'player_pos_via', value: vp });
        send({ type: 'dc_save', key: 'player_pos_off', value: vf });
        pushLine('now using *(player+0x' + vp.toString(16) + ') +0x' + vf.toString(16));
        return;
      }
      if (pact === 'tp' || pact === 'teleport' || pact === 'goto') {
        var rest = pw.slice(2);
        if (rest.length >= 3) {                                   // explicit coordinates
          var tx = parseFloat(rest[0]), ty = parseFloat(rest[1]), tz = parseFloat(rest[2]);
          if (!isFinite(tx) || !isFinite(ty) || !isFinite(tz)) { pushLine('usage: player position tp <x> <y> <z>'); return; }
          posPending = { x: tx, y: ty, z: tz };
          pushLine('teleporting to ' + tx.toFixed(1) + ', ' + ty.toFixed(1) + ', ' + tz.toFixed(1) + ' via SetPos');
          return;
        }
        var mk = rest.join(' ').trim();                           // or a saved waypoint
        if (!mk) { pushLine('usage: player position tp <x> <y> <z> | player position goto <name>'); return; }
        var m = posMarks[mk];
        if (!m) { pushLine('no waypoint called "' + mk + '" — `player position marks` lists them'); return; }
        posPending = { x: m[0], y: m[1], z: m[2] };
        pushLine('teleporting to "' + mk + '" via SetPos');
        return;
      }
      if (pact === 'nudge') {
        // Reports WHICH failure occurred, and mirrors every line to the host log so a result can be
        // read from the log file rather than transcribed off the screen.
        var diag = function (t) { pushLine(t); log('POSTEST ' + t); };
        var dx = parseFloat(pw[2] || '0'), dy = parseFloat(pw[3] || '0'), dz = parseFloat(pw[4] || '0');
        if (POS_OFF === null) { diag('no offset set — run `player position scan` first'); return; }
        var pl0 = ninjaPlayer();
        if (!pl0) { diag('no player loaded (are you in a level?)'); return; }
        var cur0 = posRead();
        if (!cur0) { diag('could not read position at +0x' + POS_OFF.toString(16)); return; }
        var wx = cur0.x + dx, wy = cur0.y + dy, wz = cur0.z + dz;
        diag('offset +0x' + POS_OFF.toString(16) + '  player ' + pl0);
        diag('  before : ' + cur0.x.toFixed(1) + ', ' + cur0.y.toFixed(1) + ', ' + cur0.z.toFixed(1));
        posPending = { x: wx, y: wy, z: wz };
        diag('  asking the engine — ZGEOM vtable slot ' + ZGEOM_SETPOS_SLOT + '...');
        var a1 = posRead();
        diag('  written: ' + (a1 ? a1.x.toFixed(1) + ', ' + a1.y.toFixed(1) + ', ' + a1.z.toFixed(1) : 'read failed')
             + (a1 && Math.abs(a1.x - wx) < 0.5 ? '   (write STUCK)' : '   (write did NOT stick)'));
        setTimeout(function () {
          var a2 = posRead();
          if (!a2) { diag('  after  : read failed'); return; }
          diag('  after  : ' + a2.x.toFixed(1) + ', ' + a2.y.toFixed(1) + ', ' + a2.z.toFixed(1));
          diag(Math.abs(a2.x - cur0.x) < Math.abs(a2.x - wx)
               ? '  -> engine put it BACK (it owns this field; needs its own setter)'
               : '  -> value HELD. if you did not move on screen, this is a COPY of the position');
        }, 250);
        return;
      }
      if (pact === 'save' || pact === 'mark') {
        var nm2 = pw.slice(2).join(' ').trim() || 'here';
        var cur1 = posRead();
        if (!cur1) { pushLine('no position to save'); return; }
        posMarks[nm2] = [cur1.x, cur1.y, cur1.z]; posMarksSave();
        pushLine('saved "' + nm2 + '" at ' + cur1.x.toFixed(1) + ', ' + cur1.y.toFixed(1) + ', ' + cur1.z.toFixed(1));
        return;
      }
      if (pact === 'marks' || pact === 'list') {
        var ks = Object.keys(posMarks);
        if (!ks.length) { pushLine('no waypoints — `player position save <name>`'); return; }
        for (var i2 = 0; i2 < ks.length; i2++) {
          var v2 = posMarks[ks[i2]];
          pushLine('  ' + ks[i2] + '   ' + v2.map(function (n3) { return n3.toFixed(1); }).join(', '));
        }
        return;
      }
      if (pact === 'forget') {
        var fn2 = pw.slice(2).join(' ').trim();
        if (!posMarks[fn2]) { pushLine('no waypoint called "' + fn2 + '"'); return; }
        delete posMarks[fn2]; posMarksSave(); pushLine('forgot "' + fn2 + '"'); return;
      }
      var pp2 = posRead();
      if (POS_OFF === null) { pushLine('no offset yet — run `player position scan`'); return; }
      pushLine(pp2 ? ('x ' + pp2.x.toFixed(2) + '  y ' + pp2.y.toFixed(2) + '  z ' + pp2.z.toFixed(2)
                      + '   (+0x' + POS_OFF.toString(16) + ')')
                   : 'no player loaded');
      return;
    }
    if (name === 'spawn') {
      var sw = cmd.split(/\s+/).slice(1).map(function (x) { return x.toLowerCase(); });
      var swhat = sw[0] || '';
      if (!swhat || swhat === 'help' || swhat === 'list') {
        pushLine('spawn test                    our own custom prop (mesh + collision, no donor)');
        pushLine('spawn test_terrain            big platform (500x500) with a wall on one side');
        pushLine('spawn test_terrain2           10x bigger platform (5000x5000) with a wall');
        pushLine('spawn test <x> <y> <z>        ...at an exact world position');
        pushLine('spawn blank                   empty level + platform + spawn on top of it');
        pushLine('spawn point                   start/restart puts the player where you stand');
        pushLine('spawn point <x> <y> <z>       ...at an exact world position');
        pushLine('spawn point go | show | off   move there now / inspect / clear');
        pushLine('spawn hiro_table              clone the table just in front of you, with collision');
        pushLine('spawn hiro_table <x> <y> <z>  ...or at an exact world position');
        pushLine('spawn hiro_table prim <id>    ...built with a different mesh (PrimId)');
        pushLine('spawn hiro_table bounds <hx> <hy> <hz>   ...with custom collision half-extents');
        pushLine('spawn hiro_table centre <x> <y> <z>     ...move the collision box locally');
        pushLine('  the clone is protected, so `world clear` / `world empty` leave it standing');
        pushLine('  `player position show` prints coordinates you can paste in');
        return;
      }
      if (swhat === 'blank' || swhat === 'level') {
        // One command for "a level that is just my platform": empty the world, spawn the big test
        // terrain, then put the spawn point ON TOP of it so a restart returns you there. Sequenced
        // with delays because `world empty` walks memory across frames and the spawn is deferred to
        // Frida's thread -- each step needs the previous one to have finished.
        pushLine('level blank: emptying the level...');
        runCommand('world empty');
        setTimeout(function () {
          pushLine('level blank: spawning the platform...');
          runCommand('spawn test_terrain2');
          setTimeout(function () {
            if (!spawnLastPlatform) {
              pushLine('level blank: platform did not spawn — is it installed in this level?');
              pushLine('  python Tools/build_props_into_level.py <level.zip>');
              return;
            }
            var t = [spawnLastPlatform.x, spawnLastPlatform.topY + 40, spawnLastPlatform.z];
            spawnPoint = t;
            send({ type: 'dc_save', key: 'spawn_point', value: t });
            spawnApply('level blank');
            pushLine('level blank: spawn set to the platform top (' +
                     t.map(function (v) { return v.toFixed(0); }).join(', ') + ')');
            pushLine('  restart now lands you here. Re-run `level blank` after a reload to');
            pushLine('  put the platform back — it is a runtime clone, not saved in the level.');
          }, 2500);
        }, 4000);
        return;
      }
      if (swhat === 'calc') {
        // What did the CalcCenSize hook actually see? Separates "hook never ran" from "ran but our
        // prim never appeared" -- two different bugs that both look like "no collision".
        var keys = Object.keys(calcPrims);
        pushLine('calc: ' + calcSeen + ' call(s), ' + keys.length + ' distinct prim(s), err=' + calcErr);
        pushLine('  platformPrim=' + platformPrim + '  caught=' + (platformBg ? '0x' + platformBg.toString(16) : 'NO'));
        pushLine('  seen: ' + keys.slice(0, 14).join(' '));
        return;
      }
      if (swhat === 'solid') {
        // Fire the collision registration by hand. The automatic path runs from the level-load
        // watcher, which has silently swallowed features twice now via its early-outs -- this
        // separates "the mechanism is broken" from "the trigger did not fire".
        pushLine('spawn solid: platformPos=' + (platformPos ? platformPos.join(', ') : 'NOT SET') +
                 '  prim=' + platformPrim);
        var okk = solidifyBakedProp(platformPrim);
        pushLine('spawn solid: ' + (okk ? 'registered' : 'FAILED (see lines above)'));
        return;
      }
      if (swhat === 'platform') {
        // `spawn platform <x> <y> <z>` -- tell the console where the BAKED platform sits so it can
        // find it without a full-memory scan. Persisted, and replayed at startup by runtime_hooks.
        if (sw.length >= 4 && isFinite(parseFloat(sw[1]))) {
          platformPos = [parseFloat(sw[1]), parseFloat(sw[2]), parseFloat(sw[3])];
          if (sw[4] && isFinite(parseInt(sw[4], 10))) platformPrim = parseInt(sw[4], 10);
          send({ type: 'dc_save', key: 'platform_pos', value: platformPos });
          pushLine('spawn platform: baked platform at (' +
                   platformPos.map(function (v) { return v.toFixed(0); }).join(', ') + ')');
        } else {
          pushLine('spawn platform: ' + (platformPos ? platformPos.join(', ') : 'not set'));
          pushLine('usage: spawn platform <x> <y> <z>');
        }
        return;
      }
      if (swhat === 'point') {
        var pmode = sw[1] || '';
        if (pmode === 'show') {
          pushLine('spawn point: ' + (spawnPoint
            ? '(' + spawnPoint.map(function (v) { return v.toFixed(0); }).join(', ') + ')'
            : 'not set'));
          var now = spawnPosRead();
          pushLine('  you are at: ' + (now ? '(' + now.map(function (v) { return v.toFixed(0); }).join(', ') + ')'
                                            : 'unknown — no level loaded'));
          return;
        }
        if (pmode === 'off' || pmode === 'clear') {
          spawnPoint = null; spawnLastPlayer = 0;
          send({ type: 'dc_save', key: 'spawn_point', value: null });
          pushLine('spawn point: cleared — the level places you normally again');
          return;
        }
        if (pmode === 'go') {
          if (!spawnPoint) { pushLine('spawn point: not set'); return; }
          pushLine(spawnPosWrite(spawnPoint[0], spawnPoint[1], spawnPoint[2])
            ? 'spawn point: moved you there' : 'spawn point: no player loaded');
          return;
        }
        var tgt;
        if (sw.length >= 4 && isFinite(parseFloat(sw[1]))) {
          tgt = [parseFloat(sw[1]), parseFloat(sw[2]), parseFloat(sw[3])];
        } else {
          tgt = spawnPosRead();
          if (!tgt) { pushLine('spawn point: player position unknown — load a level first'); return; }
        }
        spawnPoint = tgt;
        // deliberately NOT resetting spawnLastPlayer/spawnLastRoom: that looked like a level load,
        // so merely SETTING the point teleported you (and, with the reference mismatch, into the
        // ground). Setting a spawn point should never move you -- use `spawn point go` for that.
        send({ type: 'dc_save', key: 'spawn_point', value: tgt });
        pushLine('spawn point: set to (' + tgt.map(function (v) { return v.toFixed(0); }).join(', ') + ')');
        pushLine('  applied whenever a level loads or restarts');
        pushLine('  spawn point go | show | off');
        return;
      }
      var sIsTerrain2 = (swhat === 'test_terrain2' || swhat === 'terrain2' || swhat === 'testterrain2');
      var sIsTerrain = !sIsTerrain2 &&
        (swhat === 'test_terrain' || swhat === 'terrain' || swhat === 'testterrain');
      var sIsTest = (swhat === 'test' || swhat === 'testprop' || swhat === 'custom');
      if (sIsTest || sIsTerrain || sIsTerrain2 || swhat === 'hiro_table' || swhat === 'hirotable' || swhat === 'table') {
        // Deferred to Frida's own thread: the clone path trips debug INT3s, and an INT3 on the render
        // thread (where this handler runs, inside EndScene) kills the process instead of throwing.
        var sat = null, sbounds = null, scentre = null;
        var sprim = sIsTerrain2 ? tlPickPrim(TL_TERRAIN2_PRIMS)
                   : (sIsTerrain ? tlPickPrim(TL_TERRAIN_PRIMS)
                   : (sIsTest ? tlPickPrim(TL_TEST_PRIMS) : 0));
        if ((sIsTest || sIsTerrain || sIsTerrain2) && !sprim) {
          pushLine('spawn: this level has no custom props installed —');
          pushLine('  run  python Tools/build_props_into_level.py <level.zip>  then add the ids');
          return;
        }
        var ci = sw.indexOf('centre');
        if (ci < 0) ci = sw.indexOf('center');
        if (ci >= 0) {
          scentre = [parseFloat(sw[ci+1]), parseFloat(sw[ci+2]), parseFloat(sw[ci+3])];
          if (scentre.some(function (v) { return !isFinite(v); })) { pushLine('spawn: centre needs <x> <y> <z>'); return; }
          sw = sw.slice(0, ci);
        }
        var bi = sw.indexOf('bounds');
        if (bi >= 0) {
          sbounds = [parseFloat(sw[bi+1]), parseFloat(sw[bi+2]), parseFloat(sw[bi+3])];
          if (sbounds.some(function (v) { return !isFinite(v); })) { pushLine('spawn: bounds needs <hx> <hy> <hz>'); return; }
          sw = sw.slice(0, bi);
        }
        var pi = sw.indexOf('prim');
        if (pi >= 0) {
          sprim = parseInt(sw[pi + 1], 10) || 0;
          if (!sprim) { pushLine('spawn: usage ... prim <chunk id>'); return; }
          sw = sw.slice(0, pi);
        }
        if (sw.length >= 4) {
          var sx = parseFloat(sw[1]), sy = parseFloat(sw[2]), sz = parseFloat(sw[3]);
          if (!isFinite(sx) || !isFinite(sy) || !isFinite(sz)) {
            pushLine('spawn: need three numbers, e.g. spawn hiro_table -4200 -170 20100'); return;
          }
          sat = [sx, sy, sz];
        } else if (sw.length > 1) {
          pushLine('spawn: give all three coordinates (x y z), or none to spawn in front of you'); return;
        }
        pushLine(sprim ? 'spawn: building ' + swhat + ' (prim ' + sprim + ')...'
                       : 'spawn: cloning hiro_table...');
        setTimeout(function () { try { worldSpawnTable(sat, sprim, sbounds, scentre); } catch (e) { pushLine('spawn: ' + e); } }, 30);
        return;
      }
      pushLine('unknown: spawn ' + swhat + '   (try `spawn list`)');
      return;
    }
    if (name === 'geompool') {
      /* Does a geom's address follow from its LIST INDEX?
         A room list chains geoms by uint16 index (m_iPrev +0x5c, m_iNext +0x5e) and a geom never
         stores its own index, so one geom tells us nothing -- but the chain checks itself: if the
         index is (addr - base) / stride, then for the player's geom P with next index N, the geom
         at base + N*stride must be real AND its prev must point back at P. That is one test per
         candidate base, so every one can be tried.
         It matters because a second player's body is only drawn if its geom is in a room list, and
         a list holds indices: a geom allocated by the generic NewOp(112), which is what the
         second-player recipe uses, could never have an index at all.
         ⚠ This lives in the CONSOLE on purpose. The same measurement from a second frida session
         hooked CalcCenSize while this agent already had it -- the terrain never went solid and the
         level came up with no ground to stand on. One agent, one set of hooks. */
      var P = null;
      try {
        var gg = tlU32(0x86382c, 0);
        var pp = gg ? tlU32(gg, 0xa2c) : 0;
        P = pp ? ptr(tlU32(pp, 4)) : null;
      } catch (e) { P = null; }
      if (!P || P.isNull()) { pushLine('geompool: no player geom (load a level first)'); return; }
      var pa = P.toUInt32();
      var nxt = P.add(0x5e).readU16(), prv = P.add(0x5c).readU16();
      pushLine('geompool: player geom ' + P + ' prev=' + prv + ' next=' + nxt +
               ' room=' + P.add(0x5a).readU16() + ' draw=' + P.add(0x58).readU16());
      if (!nxt && !prv) { pushLine('geompool: that geom is in no list -- nothing to solve'); return; }
      function saneGeom(bg) {
        try {
          var zg = tlU32(bg, 0x60);
          return !!zg && tlU32(ptr(zg), 4) === ptr(bg).toUInt32();
        } catch (e) { return false; }
      }
      var strides = [0x70, 0x80, 0x60, 0x74];
      for (var si = 0; si < strides.length; si++) {
        var stride = strides[si], fits = [];
        for (var idx = 0; idx < 65536 && fits.length < 4; idx++) {
          var base = pa - idx * stride;
          if (base <= 0x10000) break;
          var ok = true;
          if (nxt) {
            var nb = ptr(base + nxt * stride);
            if (!saneGeom(nb) || nb.add(0x5c).readU16() !== idx) ok = false;
          }
          if (ok && prv) {
            var pb = ptr(base + prv * stride);
            if (!saneGeom(pb) || pb.add(0x5e).readU16() !== idx) ok = false;
          }
          if (ok) fits.push({ idx: idx, base: base >>> 0 });
        }
        pushLine('geompool: stride 0x' + stride.toString(16) + ' -> ' + fits.length + ' base(s)');
        for (var fi = 0; fi < fits.length; fi++) {
          pushLine('   player would be index ' + fits[fi].idx + ', pool base 0x' +
                   fits[fi].base.toString(16));
        }
        if (fits.length) {
          // walk the chain: a real pool walks the room, a coincidence dies at once
          var bse = fits[0].base, ix = fits[0].idx, steps = 0;
          while (steps < 8) {
            var bg2 = ptr(bse + ix * stride);
            if (!saneGeom(bg2)) { pushLine('   index ' + ix + ' is not a geom -- chain breaks'); break; }
            pushLine('   idx ' + ix + ' at ' + bg2 + ' prim ' + tlU32(bg2, 0x68) +
                     ' prev ' + bg2.add(0x5c).readU16() + ' next ' + bg2.add(0x5e).readU16());
            var nx2 = bg2.add(0x5e).readU16();
            if (!nx2 || nx2 === ix) break;
            ix = nx2; steps++;
          }
          return;
        }
      }
      pushLine('geompool: no flat base fits -- the index goes through a TABLE, and');
      pushLine('   GetBaseGeomPtrFromOffset is the function that reads it');
      return;
    }
    if (name === 'tunefind') {
      /* FIND the tuning struct by what is IN it, not by a register.
         Tools/tuning_map.py reads the registration routine and gives key -> offset + default:
            +0xe8  closecombat.fInnerOrbitRadius        120.0
            +0x108 closecombat.fAttackInterval            5.0
            +0x11c closecombat.fCaptainRespawnThreshold 7500.0
         Reading esi at the `lea` gave a base whose +0x11c was 0.0, so that register is not the
         struct. Three distinctive defaults together are a fingerprint no other allocation shares. */
      var hits = [], scanned = 0;
      Process.enumerateRanges('rw-').forEach(function (r) {
        if (hits.length >= 4 || scanned > 0x10000000 || r.size > 0x4000000) return;
        scanned += r.size;
        var buf = null;
        try { buf = r.base.readByteArray(r.size & ~3); } catch (e) { return; }
        if (!buf) return;
        var f = new Float32Array(buf);
        for (var i = 0; i + 0x48 < f.length && hits.length < 4; i++) {
          if (f[i] !== 120.0) continue;                      // +0xe8
          if (f[i + 8] !== 5.0) continue;                    // +0x108 is 0x20 bytes on
          if (f[i + 13] !== 7500.0) continue;                // +0x11c
          var base = r.base.add(i * 4 - 0xe8);
          hits.push(base);
          pushLine('tunefind: tuning struct at ' + base);
          pushLine('   +0xe8=' + f[i] + '  +0x108=' + f[i + 8] + '  +0x11c=' + f[i + 13]);
        }
      });
      if (!hits.length) {
        pushLine('tunefind: no struct carries those three defaults (has a level overridden them?)');
      } else {
        tuneBase = hits[0].toUInt32() >>> 0;
        pushLine('tunefind: `peace` will use 0x' + tuneBase.toString(16));
      }
      return;
    }
    if (name === 'peace') {
      /* Stop the remote body swinging at you. closecombat.fAttackInterval is the wait between
         close-combat attacks, so a huge value is "never". It is global to close combat, which in an
         MP test level whose only enemy IS the body is exactly the intent. */
      if (!tuneFind()) {
        pushLine('peace: could not find the tuning struct');
        return;
      }
      var pw = (cmd.split(/\s+/)[1] || '').toLowerCase();
      if (pw === 'on' || pw === 'off') {
        /* ALL instances. One of them is what the AI reads and there is no telling which from the
           outside, so every copy gets the same value -- patching a template as well costs nothing.
           fAttackVariation (+0x110) goes too: a huge interval with a 450 variation can still roll
           a short wait. */
        var wrote = [];
        tuneAll.forEach(function (b) {
          try {
            var iv = ptr(b + 0x108), vr = ptr(b + 0x110);
            if (pw === 'on') {
              if (tuneSaved[b] === undefined) tuneSaved[b] = [iv.readFloat(), vr.readFloat()];
              iv.writeFloat(99999.0);
              vr.writeFloat(0.0);
            } else {
              var old2 = tuneSaved[b] || [5.0, 450.0];
              iv.writeFloat(old2[0]);
              vr.writeFloat(old2[1]);
            }
            wrote.push('0x' + b.toString(16) + ':' + iv.readFloat().toFixed(0));
          } catch (e) { }
        });
        pushLine('peace ' + pw + ': interval+variation written to ' + wrote.length +
                 ' instance(s) -> ' + wrote.join(' '));
        return;
      }
      pushLine('peace: tuning block 0x' + tuneBase.toString(16) + '; floats around the key:');
      for (var o = 0xf8; o <= 0x120; o += 4) {
        var v = ptr(tuneBase + o).readFloat();
        pushLine('   +0x' + o.toString(16) + ' = ' + v.toFixed(3) +
                 (o === 0x108 ? '   <- closecombat.fAttackInterval (default 5.0)' : ''));
      }
      pushLine('peace on   stop them attacking      peace off   put it back');
      return;
    }
    if (name === 'bodypeace') {
      /* STOP THE BODY ATTACKING. A placed samurai makes a fine remote body -- it is a real actor,
         so it animates itself, is solid, and (with its PrimId set) wears any character's mesh --
         but it is an ENEMY and goes for the player. The proto symbols name the switch:
         `ZSoldier::m_bCanAttack`, a bool. The actor is not the soldier though, so the soldier
         script has to be found: walk the actor's own fields for a pointer to an object whose RTTI
         name mentions Soldier. Nothing is written in this pass -- it reports what it finds, so the
         offsets are known before anything is poked. */
      var acts = [];
      try { acts = (globalThis.__mpActors ? globalThis.__mpActors(3) : []) || []; } catch (e) { }
      if (!acts.length) { pushLine('bodypeace: no actor found'); return; }
      var zg = ptr(acts[0]);
      pushLine('bodypeace: actor ' + zg + ' (vt 0x' + tlU32(zg, 0).toString(16) + ')');
      var found = 0;
      for (var off = 4; off < 0x1200 && found < 8; off += 4) {
        var v = tlU32(zg, off);
        if (v < 0x10000) continue;
        var vt = 0;
        try { vt = tlU32(ptr(v), 0); } catch (e) { continue; }
        if (vt < 0x400000 || vt > 0x900000) continue;
        var nm = null;
        try { nm = worldRtti(vt); } catch (e) { nm = null; }
        if (!nm) continue;
        if (!/soldier|script|ninja|ai/i.test(nm)) continue;
        found++;
        pushLine('   +0x' + off.toString(16) + ' -> ' + ptr(v) + '  ' + nm);
      }
      if (!found) {
        pushLine('   no Soldier-ish object among the actor fields; the script may hang off the');
        pushLine('   group or a manager instead of the actor');
        return;
      }
      /* ZSoldier::m_bCanAttack is a bool at offset 316 (0x13c) in the prototype's layout, and
         ZSamurai derives from ZSoldier. Retail may have moved it, so the bytes around there are
         printed first: a bool reads 0 or 1, and its neighbours being 0/1 too is what a run of
         flags looks like. `bodypeace on` writes 0, `bodypeace off` writes 1. */
      var sc = ptr(tlU32(zg, 0x73c));
      var arg = (cmd.split(/\s+/)[1] || '').toLowerCase();
      var row = [];
      for (var b = 0x130; b <= 0x148; b++) {
        try { row.push(sc.add(b).readU8()); } catch (e) { row.push('?'); }
      }
      pushLine('   script ' + sc + ' bytes 0x130..0x148: ' + row.join(' '));
      if (arg === 'on' || arg === 'off') {
        var val = (arg === 'off') ? 1 : 0;
        try {
          sc.add(0x13c).writeU8(val);
          pushLine('   m_bCanAttack(+0x13c) <- ' + val + '; now reads ' + sc.add(0x13c).readU8());
          pushLine('   walk up to it and see whether it still swings');
        } catch (e) { pushLine('   write failed: ' + e); }
      } else {
        pushLine('   `bodypeace on` to switch attacking off, `bodypeace off` to put it back');
      }
      return;
    }
    if (name === 'bodyclip') {
      /* PLAY ANY CLIP ON THE BODY, BY NAME. The level's .ANM holds 790 of them and the body wears
         that whole collection, so this is also how an ability is tried:
             bodyclip /KujiMagic/KujiFireball      bodyclip /CloseCombat/Block
             bodyclip /Movement/Sprint/Forward     bodyclip /Ambient/PickBerry
         Resolution is ZActor::GetAnimOffset(const char*) -- slot 383, the overload that takes a
         STRING (382 takes a Header* and would read a string pointer as one). */
      var cw = cmd.split(/\s+/), cname = cw[1] || '';
      if (cname === 'probe') {
        /* Ask for one name in every spelling the resolver might want, and play nothing. */
        var pname = cw[2] || '/TenguWanderer/Walk';
        var pacts = [];
        try { pacts = (globalThis.__mpActors ? globalThis.__mpActors(3) : []) || []; } catch (e) { }
        if (!pacts.length) { pushLine('bodyclip probe: no body found'); return; }
        pacts.forEach(function (z) {
          var pr = globalThis.__mpClipProbe ? globalThis.__mpClipProbe(z, pname) : null;
          pushLine('bodyclip probe ' + pname + ': asked body ' + z);
          if (pr && pr.said) pushLine('  last: ' + pr.said);
        });
        pushLine('  run it again to see the answers (also in hooks.log)');
        return;
      }
      if (!cname) {
        pushLine('bodyclip <name>   e.g. /Movement/Sprint/Forward, /KujiMagic/KujiFireball');
        pushLine('  (clip names live in the level .ANM: 321 /Movement, 89 /CloseCombat,');
        pushLine('   43 /Damage, 37 /Special_moves, 31 /KujiMagic)');
        return;
      }
      var cacts = [];
      try { cacts = (globalThis.__mpActors ? globalThis.__mpActors(3) : []) || []; } catch (e) { }
      if (!cacts.length) { pushLine('bodyclip: no body found (join a session first)'); return; }
      cacts.forEach(function (z) {
        var r = globalThis.__mpClipByName ? globalThis.__mpClipByName(z, cname, true) : null;
        pushLine('bodyclip ' + cname + ': asked body ' + z +
                 (r && r.said ? ('  (last: ' + r.said + ')') : ''));
      });
      pushLine('  run it again to see what each body reported');
      return;
    }
    if (name === 'bodygait') {
      /* GAIT AND IDLE, live. Both came out of the prototype rather than experiment, so both are
         switchable from here: a test round should never need a rebuild to undo. */
      var gw = cmd.split(/\s+/), gsub = (gw[1] || '').toLowerCase();
      if (gsub === 'on' || gsub === 'off') {
        MP_GAIT = gsub === 'on';
        pushLine('bodygait ' + gsub + ': movement orders go through ' +
                 (MP_GAIT ? "the script's move goal, which carries a moveset"
                          : 'ZActor::MoveToPosition (no moveset)'));
        return;
      }
      if (gsub === 'idle') {
        var gm = (gw[2] || '').toLowerCase();
        if (gm !== 'goal' && gm !== 'anim' && gm !== 'off') {
          pushLine('bodygait idle goal|anim|off   (now: ' + MP_IDLE_MODE + ')');
          pushLine('  goal = StartIdleGoal (slot 26), anim = idle on + StopAllAnims (358/96)');
          return;
        }
        MP_IDLE_MODE = gm;
        pushLine('bodygait idle ' + gm + ': what a body does when its player stops moving');
        return;
      }
      if (gsub === 'lead') {
        var lv = parseFloat(gw[2]);
        if (isFinite(lv)) MP_LEAD_S = lv;
        pushLine('bodygait lead ' + MP_LEAD_S + 's  (destination is led by speed x this, max ' +
                 MP_LEAD_MAX + ' units -- a FAR goal makes the engine run, a near one walk)');
        return;
      }
      if (gsub === 'speed') {
        var v1 = parseFloat(gw[2]), v2 = parseFloat(gw[3]), v3 = parseFloat(gw[4]);
        if (isFinite(v1)) MP_STOP = v1;
        if (isFinite(v2)) MP_WALK_MAX = v2;
        if (isFinite(v3)) MP_RUN_MAX = v3;
        pushLine('bodygait speed: still < ' + MP_STOP + ' <= walk < ' + MP_WALK_MAX +
                 ' <= run < ' + MP_RUN_MAX + ' <= sprint  (units/sec)');
        return;
      }
      pushLine('bodygait: ' + (MP_GAIT ? 'on (script move goal)' : 'off (plain move order)') +
               ', idle ' + MP_IDLE_MODE +
               (mpGaitStat.task ? ', task ' + mpGaitStat.task : ''));
      pushLine('  thresholds: still < ' + MP_STOP + ' <= walk < ' + MP_WALK_MAX +
               ' <= run < ' + MP_RUN_MAX + ' <= sprint');
      pushLine('  orders: walk ' + mpGaitStat.walk + ', run ' + mpGaitStat.run +
               ', sprint ' + mpGaitStat.sprint);
      pushLine('  stops: ' + mpGaitStat.idle + ' (goal ' + mpGaitStat.goal +
               ', anim ' + mpGaitStat.anim + ', failed ' + mpGaitStat.fail + ')');
      if (mpGaitStat.last) pushLine('  last: ' + mpGaitStat.last);
      pushLine('  bodygait on|off | idle goal|anim|off | speed <still> <walk> <run>');
      return;
    }
    if (name === 'bodyanim') {
      /* DRIVE A REMOTE BODY'S ANIMATION BY HAND.

         The body is a placed enemy, so until its script is switched off it hunts the player and
         picks its own animations. `__mpCalmBody` takes the script away (ZSoldier::m_bDisabled);
         this drives what is left:

             bodyanim still          stop it animating itself (idle loop off, running clips off)
             bodyanim resume         give its own animation back
             bodyanim clip <n>       play clip <n> of ITS OWN set, looping
             bodyanim scan [n]       how far GetAnimHeader answers (⚠ it answers for ANY
                                     number -- base+offset arithmetic, no validation, so this
                                     counts nothing on its own)
             bodyanim watch [off]    log the ENGINE's own calls to 383/384/100

         The calls are virtual-slot calls on the body's own vtable -- no retail address needed. The
         slot numbers are the prototype's, and they are this build's: proto ZFFActor has exactly
         415 virtual slots and so does the retail table at 0x78adf4, proto ZFFPlayer 394 and retail
         394, and slot 144 is ZActor::MoveToMatPos, which the body beam has used all along.
         ⚠ The player is NOT a ZActor (ZFFPlayer derives from ZPlayer), and its table diverges:
         slot 384 is GetMaxSlope there, not GetAnimHeader. Only call these on a body. */
      var acts0 = [];
      try { acts0 = (globalThis.__mpActors ? globalThis.__mpActors(3) : []) || []; } catch (e) { }
      if (!acts0.length) { pushLine('bodyanim: no body found (join a session first)'); return; }
      var sub = (cmd.split(/\s+/)[1] || '').toLowerCase();
      var num = parseInt(cmd.split(/\s+/)[2] || '0', 10) || 0;
      if (sub === 'watch') {
        /* Record the engine's own animation calls -- the only reliable source for the key format
           now that every invented spelling has failed. */
        var wWant = (cmd.split(/\s+/)[2] || 'on').toLowerCase() !== 'off';
        var wr = globalThis.__mpAnimWatch
               ? globalThis.__mpAnimWatch(acts0[0], wWant) : null;
        pushLine('bodyanim watch ' + (wWant ? 'on' : 'off') + ': ' +
                 (wr && wr.on ? 'listening on slots 383/384/100 of ' + acts0[0]
                              : 'stopped') + (wr && wr.err ? ('  ' + wr.err) : ''));
        if (wWant) {
          pushLine('  walk around for a few seconds, then read hooks.log (or `bodyanim watch off`)');
        }
        return;
      }
      if (sub === 'still' || sub === 'resume') {
        acts0.forEach(function (z) { globalThis.__mpBodyAnim(z, sub); });
        pushLine('bodyanim ' + sub + ': asked ' + acts0.length + ' body/bodies');
        pushLine('  run it again to see what each one reported');
        acts0.forEach(function (z) {
          pushLine('   ' + z + ': ' + (globalThis.__mpBodyAnimSaid(z) || '(not run yet)'));
        });
        return;
      }
      if (sub === 'clip') {
        globalThis.__mpBodyAnim(acts0[0], 'clip', num, true);
        pushLine('bodyanim clip ' + num + ' -> body ' + acts0[0]);
        pushLine('   last report: ' + (globalThis.__mpBodyAnimSaid(acts0[0]) || '(not run yet)'));
        return;
      }
      if (sub === 'scan') {
        /* WHICH CLIPS THIS ACTOR HAS. GetAnimHeader(i) (slot 384) answers with a clip or null, so
           the set is readable without guessing. Read-only: nothing is played. */
        var zb = ptr(acts0[0]);
        try {
          var vtb = ptr(worldU32(zb, 0));
          var gh = new NativeFunction(vtb.add(384 * 4).readPointer(), 'pointer',
                                      ['pointer', 'uint'], 'thiscall');
          var have = [], top = num || 64;
          for (var ci = 0; ci < top; ci++) {
            var h2 = gh(zb, ci);
            if (!h2.isNull()) have.push(ci);
          }
          pushLine('bodyanim scan: ' + have.length + ' of the first ' + top +
                   ' indices are clips on ' + acts0[0]);
          /* RANGES, not 199 loose numbers: what matters is "the whole set is there" and which
             indices are missing, and a wall of digits is what overflowed the panel in the first
             place. */
          var runs = [], a0 = null, prev = null;
          have.forEach(function (v) {
            if (a0 === null) { a0 = prev = v; return; }
            if (v === prev + 1) { prev = v; return; }
            runs.push(a0 === prev ? String(a0) : (a0 + '-' + prev));
            a0 = prev = v;
          });
          if (a0 !== null) runs.push(a0 === prev ? String(a0) : (a0 + '-' + prev));
          pushLine('   clips at ' + runs.join(', '));
          var missing = [];
          for (var mi = 0; mi <= top && missing.length < 24; mi++) {
            if (have.indexOf(mi) < 0) missing.push(mi);
          }
          if (missing.length) pushLine('   not clips: ' + missing.join(' '));
        } catch (e) { pushLine('bodyanim scan failed: ' + e); }
        return;
      }
      if (sub === 'why') {
        /* IS THE ENGINE REFUSING THE MOVE? Every frame's move is compared with what the actor's
           position actually became, so a body that trails its player is either slow smoothing or
           an engine that resolved the position itself. This says which. */
        var rows = globalThis.__mpMissReport ? globalThis.__mpMissReport() : [];
        if (!rows.length) { pushLine('bodyanim why: no body has been moved yet'); return; }
        rows.forEach(function (r) {
          pushLine(r.body + ': ' + r.calls + ' moves, ' + r.refused + ' ended somewhere else (' +
                   (r.calls ? (100 * r.refused / r.calls).toFixed(0) : '0') + '%), worst ' +
                   r.worst.toFixed(0) + ' units');
          r.last.forEach(function (l) { pushLine('     ' + l); });
        });
        pushLine('  "moved 0" on those lines means the engine would not move it at all --');
        pushLine('  collision or the pathfinder, not the smoothing.');
        return;
      }
      if (sub === 'pose') {
        /* POSE THE BODY FROM THE GPU SIDE. `bodyanim pose on` makes every body we steer wear the
           pose the local player is drawn with -- the proof that a body can be posed without its
           AI, and the groundwork for wearing the REMOTE player's pose instead. */
        var pw2 = (cmd.split(/\s+/)[2] || '').toLowerCase();
        if (pw2 === 'on' || pw2 === 'off') {
          mpPoseOn = (pw2 === 'on') ? 1 : 0;
          mpPoseStat = { seen: 0, mine: 0, theirs: 0, wrote: 0, said: 0 };
          pushLine('bodyanim pose ' + pw2);
          return;
        }
        pushLine('bodyanim pose on|off   (now: ' + (mpPoseOn ? 'on' : 'off') + ')');
        pushLine('   palettes seen ' + mpPoseStat.seen + ', the player\'s ' + mpPoseStat.mine +
                 ', a body\'s ' + mpPoseStat.theirs + ', substituted ' + mpPoseStat.wrote);
        return;
      }
      if (sub === 'calm' || sub === 'ai') {
        /* THE AI SWITCH, LIVE. m_bDisabled takes the script away; it is also the suspect for
           "can only see a players shadown not the model", since a script that never ran may be
           what poses the character. Flip it and look. */
        var want = (cmd.split(/\s+/)[2] || '').toLowerCase();
        if (want === 'on' || want === 'off') {
          globalThis.__mpCalmWanted = (want === 'on') ? 1 : 0;
          acts0.forEach(function (z) {
            var r2 = globalThis.__mpCalmBody(z, want === 'on');
            pushLine('   ' + z + ': ' + (r2 ? ('m_bDisabled=' + r2.disabled + ' m_bCanAttack=' +
                     r2.canAttack + ' (script ' + r2.script + ')') : 'no script found'));
          });
          pushLine('bodyanim calm ' + want + ': and new bodies will ' +
                   (want === 'on' ? 'be calmed' : 'keep their AI'));
          return;
        }
        pushLine('bodyanim calm on|off   (now: ' +
                 (globalThis.__mpCalmWanted === 0 ? 'off' : 'on') + ')');
        return;
      }
      pushLine('bodyanim still | resume | clip <n> | scan [n] | watch [off] | why | ' +
               'calm on|off | pose on|off');
      pushLine('  watch = record the engine-s own animation calls (the reliable way to learn');
      pushLine('          how clips are addressed); see also `bodyclip` and `bodyclip probe`');
      pushLine('   bodies: ' + acts0.join(' '));
      return;
    }
    if (name === 'bodyprim') {
      /* CAN A BODY WEAR ANOTHER CHARACTER? `chardisp` showed 0x5c4a90 returns the PrimId for
         whoever the player is (4779 for Hiro), and PrimId at geom+0x68 is what drives the drawn
         mesh. If an actor accepts a new prim, then "each player plays who they want" is a number
         per player: real animation, real collision, no custom renderer.
         The test verifies ITSELF rather than needing eyes: every DrawIndexedPrimitive is tallied by
         (vertex count, primitive count) for two seconds before and after the write, so a mesh that
         really changed shows up as a signature that appears or vanishes. 4779 is Hiro's body.
         Known risk from the prop work: a PrimId written after the geom is live may need a device
         reset to show -- if the census does not budge, that is the answer, not a mystery. */
      var want = parseInt((cmd.split(/\s+/)[1] || '4779'), 10);
      if (!ghostInstall()) { pushLine('bodyprim: cannot hook the device -- ' + ghostFail); return; }
      var acts = [];
      try { acts = (globalThis.__mpActors ? globalThis.__mpActors(2) : []) || []; } catch (e) { }
      if (!acts.length) { pushLine('bodyprim: no actor found to dress (is a body placed?)'); return; }
      var zg = ptr(acts[0]), bg = ptr(tlU32(zg, 4));
      if (bg.isNull()) { pushLine('bodyprim: that actor has no geom'); return; }
      var was = tlU32(bg, 0x68);
      pushLine('bodyprim: actor ' + zg + ' geom ' + bg + ' prim ' + was + ' -> ' + want);
      bpBefore = {}; bpAfter = null; bpOn = 1;
      setTimeout(function () {
        // two seconds of "before", then the write, then two seconds of "after"
        var before = bpBefore;
        bpBefore = {};
        try { bg.add(0x68).writeU32(want); } catch (e) { pushLine('bodyprim: write threw ' + e); }
        pushLine('bodyprim: prim is now ' + tlU32(bg, 0x68) + '; watching what is drawn...');
        setTimeout(function () {
          bpOn = 0;
          var after = bpBefore;
          var keys = {};
          Object.keys(before).forEach(function (k) { keys[k] = 1; });
          Object.keys(after).forEach(function (k) { keys[k] = 1; });
          var gone = [], fresh = [];
          Object.keys(keys).forEach(function (k) {
            var b = before[k] || 0, a2 = after[k] || 0;
            if (b > 0 && a2 === 0) gone.push(k);
            if (b === 0 && a2 > 0) fresh.push(k);
          });
          pushLine('bodyprim: signatures that STOPPED drawing: ' + (gone.join(' ') || 'none'));
          pushLine('bodyprim: signatures that STARTED drawing: ' + (fresh.join(' ') || 'none'));
          if (fresh.length) {
            pushLine('bodyprim: the mesh CHANGED -- a body can wear another character');
          } else {
            pushLine('bodyprim: nothing new is drawn; the prim took but the draw did not follow');
            pushLine('   (that is the device-reset case from the prop work, not a dead end)');
          }
        }, 2000);
      }, 2000);
      return;
    }
    if (name === 'chardisp') {
      /* The player's CHARACTER DISPATCH. All seven character patterns in the exe --
         *Hero_01 *Futo_01 *Suzume_01 *Kunoichi_01 *Tora_01 *Ninja_01 *Sniper_01 -- are referenced
         from one function at 0x5c4a90, a thiscall sitting just before ZFFPlayer::PostLoad. Its
         shape is `mov edx, <pattern>; mov ecx, <object>; call` -- a find-by-name. The level really
         does contain nodes with those names (ours has Suzume_01 and Futo_01), so this is how the
         engine turns "which ninja" into "which body in the scene".
         If that is right, a second body of a CHOSEN character is this same call with a different
         name -- which is what "let each player play the character they want" needs. Watch it. */
      if (charHooked) { pushLine('chardisp: already watching (' + charHits.length + ' call(s))'); return; }
      try {
        Interceptor.attach(ptr(0x5c4a90), {
          onEnter: function () { this.me = this.context.ecx; },
          onLeave: function (r) {
            if (charHits.length >= 12) return;
            var row = 'this=' + this.me + ' -> ' + r;
            try {
              if (!r.isNull()) {
                // if it returns an object, show its vtable and any name pointer at +0x6c
                row += ' vt=0x' + (tlU32(r, 0) >>> 0).toString(16);
                var np = tlU32(r, 0x6c);
                if (np > 0x10000) {
                  try { row += ' name="' + ptr(np).readCString() + '"'; } catch (e) { }
                }
              }
            } catch (e) { }
            charHits.push(row);
            /* STREAM each call to the log. The 4-second summary fires long before she has had time
               to log in and swap character, so a swap five minutes later has to land in the log on
               its own. */
            log('chardisp: ' + row);
          }
        });
        charHooked = 1;
        pushLine('chardisp: watching 0x5c4a90 -- every call is written to the log as it happens');
        setTimeout(function () {
          pushLine('chardisp: ' + charHits.length + ' call(s)');
          charHits.slice(0, 8).forEach(function (h) { pushLine('   ' + h); });
        }, 4000);
      } catch (e) { pushLine('chardisp: ' + e); }
      return;
    }
    if (name === 'ghost') {
      var gw = cmd.split(/\s+/).slice(1);
      var g0 = (gw[0] || '').toLowerCase();
      if (g0 === 'off') { ghostOn = 0; pushLine('ghost: off (drew ' + ghostDrew + ')'); return; }
      if (g0 === 'dump') {
        /* What layout is each part's matrix in? The offset is applied to the `w` of three rows,
           which is correct for a row-major skinning matrix (world x invBind) -- a part held
           column-major, or as a rigid world matrix, keeps its translation somewhere else and the
           same edit moves it the wrong way ("the tie is showing but on the right side"). So print
           the first registers of each claimed part once and read the layout off them: a rigid
           transform has unit-length ROWS if row-major, unit-length COLUMNS if column-major. */
        if (!ghostInstall()) { pushLine('ghost: cannot hook -- ' + ghostFail); return; }
        ghostDump = {};
        ghostDumpOn = 1;
        pushLine('ghost: dumping each part the next time it draws...');
        setTimeout(function () {
          ghostDumpOn = 0;
          var kk = Object.keys(ghostDump);
          pushLine('ghost: ' + kk.length + ' part(s) sampled');
          kk.forEach(function (k) {
            var r = ghostDump[k];
            pushLine('  ' + k + '  rows |' + r.rows.join('| |') + '|   cols |' +
                     r.cols.join('| |') + '|');
            pushLine('      reg0 ' + r.r0.join(' ') + '   reg3 ' + r.r3.join(' '));
            pushLine('      w==1 rows: ' + (ghostRows[k] || '?'));
          });
        }, 2500);
        return;
      }
      if (g0 === 'parts') {
        var pk = Object.keys(ghostSet2);
        pushLine('ghost: ' + pk.length + ' part(s) claimed: ' + (pk.join('  ') || '(none yet)'));
        return;
      }
      if (g0 === 'status' || g0 === 'help') {
        pushLine('ghost [dx dy dz]   draw a second animated Hiro, offset (default 200 east)');
        pushLine('ghost learn        list every draw that shares the Hiro palette (3s)');
        pushLine('ghost off          stop');
        pushLine('  on=' + ghostOn + ' hooked=' + ghostHooked + ' draws=' + ghostDrew +
                 ' offset=' + ghostOff.join(',') + (ghostFail ? ' lastError=' + ghostFail : ''));
        return;
      }
      if (g0 === 'learn') {
        if (!ghostInstall()) { pushLine('ghost: cannot hook the device -- ' + ghostFail); return; }
        ghostSigs = {}; ghostLearn = 1; ghostOn = 1;
        pushLine('ghost: learning which draws share the Hiro palette for 3s...');
        setTimeout(function () {
          ghostLearn = 0;
          var ks = Object.keys(ghostSigs).sort(function (x, y) {
            return ghostSigs[y].n - ghostSigs[x].n;
          });
          pushLine('ghost: ' + ks.length + ' distinct draw signature(s) in 3s');
          /* A skinned part re-uploads its palette every frame, so the ones that matter show few
             distinct generations relative to their draw count; a world mesh shares one. Print the
             busiest and let the eye pick the group. */
          ks.slice(0, 18).forEach(function (k) {
            var r = ghostSigs[k];
            pushLine('   nv,pc = ' + k + '   draws x' + r.n +
                     '   palettes ' + Object.keys(r.gens).length);
          });
          var me = ghostSigs['700,782'] || ghostSigs['834,981'];
          pushLine('ghost: the known body signatures were ' + (me ? 'SEEN' : 'NOT seen') +
                   ' in this level');
          if (me) {
            // every signature drawn as often as the body belongs to the same character
            var want = me.n, picked = [];
            ks.forEach(function (k) {
              var n = ghostSigs[k].n;
              if (Math.abs(n - want) <= Math.max(2, want * 0.08)) { ghostSet2[k] = 1; picked.push(k); }
            });
            pushLine('ghost: the player is ' + picked.length + ' draw(s): ' + picked.join('  '));
            pushLine('ghost: run `ghost` now and all of them are duplicated');
          } else {
            pushLine('ghost: stand where the player is drawn and learn again');
          }
        }, 3000);
        return;
      }
      if (gw.length >= 3) {
        ghostOff = [parseFloat(gw[0]) || 0, parseFloat(gw[1]) || 0, parseFloat(gw[2]) || 0];
      }
      if (!ghostInstall()) { pushLine('ghost: cannot hook the device -- ' + ghostFail); return; }
      ghostOn = 1;
      ghostDrew = 0;
      ghostSkipped = {}; ghostWorld = {};
      pushLine('ghost: on, offset ' + ghostOff.join(', ') + ' -- look beside yourself');
      setTimeout(function () {
        var sk = Object.keys(ghostSkipped);
        pushLine('ghost: ' + ghostDrew + ' duplicate draw(s) in the last 2s' +
                 (ghostFail ? '  error: ' + ghostFail : ''));
        var wk = Object.keys(ghostWorld);
        if (wk.length) {
          pushLine('ghost: ' + wk.length + ' attached part(s) moved by their world row: ' +
                   wk.join('  '));
        }
        if (sk.length) pushLine('ghost: skipped ' + sk.join('  '));
      }, 2000);
      return;
    }

    /* ======================= SECOND PLAYER: the working sequence =======================
       Rebuilt from Tools/docs/subsystems/coop_second_player.md after the launcher exe restored
       its frozen copy of this file over a session of work. Every constant here was measured. */
    if (name === 'p2' && p2Sub(cmd, 'go')) {
      /* the whole thing in one command, in the order that works */
      if (p2Last && p2Last.gB) {
        try {
          var oldB = p2Follow ? (p2Follow.toUInt32() >>> 0) : (p2Last.mA ? p2Last.mA : 0);
          p2Follow = null;
          /* ⚠ REALLY take it out of the world. Zeroing the draw id alone left the old ninja
             standing there frozen -- the entry is still in the room's draw list -- and a swap per
             ninja piled up a body and four items each time, which is what stopped it swapping at
             all. The earlier note here, that the leftover duplicates were "harmless in a dev
             build", was wrong once swapping became a thing you do repeatedly. */
          var retB = p2RetireBody(oldB, p2Last.gB, p2Own, 'p2 go');
          pushLine('p2 go: retired the previous body' +
                   (retB.items ? (' and ' + retB.items + ' of its item(s)') : ''));
          /* ⚠ AND FORGET ITS ITEMS. p2Own records the duplicates we attached to THAT body, and
             giveown skips anything already owned -- so a second `p2 go` built a fresh clone and
             then skipped every item, leaving it with nothing. The author: "using p2 go again makes the
             clone loose the sword head tie cloth each". */
          if (p2Own) {
            var forgot = 0;
            for (var fk in p2Own) { delete p2Own[fk]; forgot++; }
            if (forgot) pushLine('p2 go: forgot ' + forgot + ' item(s) owned by the old body');
          }
        } catch (e) { }
      }
      /* `p2 giveown` last: the duplicates are per-session, so without it every relaunch left
         the clone standing there with no sword until it was run by hand. */
      /* NO `p2 revar 2` here: the clone starts with whatever variant the player has (so no hat
         unless the player is wearing one) and follows changes. Pinning the hat on permanently was
         tried and rejected -- The author wants it off by default and on when hers is on. */
      /* `p2 build pr` with no number reads the model off the LIVE PLAYER, so a rebuild is
         already "become whoever is selected". p2GoPrim overrides it for `p2 be <prim>`. */
      var steps = ['p2 build pr' + (p2GoPrim ? (' ' + p2GoPrim) : ''),
                   'p2 bind entity', 'p2 dynparent', 'p2 live',
                   'p2 draw', 'p2 attach fresh', 'p2 follow', 'p2 giveown cloth'];
      /* ⚠ THE DUPLICATED ITEMS ARE THE SUSPECT. Both remaining crashes are engine asserts about a
         GEOM -- one cannot find it registered in a list it walks (0x45e00a), the other frees one
         twice (0x437e56) -- and the items are duplicates that share resources with the originals.
         `p2 netitems off` builds the net clone without them, which localises the crash in one
         test. The test mode (`p2 go` typed by hand) always gets everything. */
      if (p2NetAuto && p2NetPid === null && !p2NetItems) {
        steps = steps.slice(0, steps.length - 1);
      }
      for (var si = 0; si < steps.length; si++) {
        /* NAME THE STEP IN THE LOG BEFORE RUNNING IT. An engine assert takes the process with it,
           so the overlay's "STOPPED at" never survives one -- but the log does. The crash at
           pc=0x435131 on switching back to Hiro has to be attributable to a step, not guessed at. */
        log('p2 go: step ' + (si + 1) + '/' + steps.length + ' -- ' + steps[si]);
        runCommand(steps[si]);
        if (!p2Last || !p2Last.mA) {
          pushLine('p2 go: STOPPED at `' + steps[si] + '` -- no body.');
          log('p2 go: STOPPED at ' + steps[si] + ' -- no body');
          return;
        }
      }
      log('p2 go: all ' + steps.length + ' steps done');
      pushLine('p2 go: done -- it should be beside you, following, turning and animating.');
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'clear')) {
      if (!p2Last || !p2Last.gB) { pushLine('p2 clear: no body'); return; }
      try {
        p2Follow = null;
        p2Last.gB.add(0x58).writeU16(0);
        var cc = tlU32(p2Last.gB, 0x3c) >>> 0;
        if (cc & 0x1000) p2Last.gB.add(0x3c).writeU32((cc & ~0x1000) >>> 0);
        pushLine('p2 clear: body retired');
      } catch (e) { pushLine('p2 clear: ' + e); }
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'bind')) {
      /* the fields a real body has that a fresh ZLNKOBJ does not. m_iAnimVariationFlags = 0 may
         leave the model resolving no variation at all; +0x54 is the geom's light list, the one
         render-state field never matched (ours came from the TENGU template). */
      if (!p2Last || !p2Last.mA) { pushLine('p2 bind: nothing built -- `p2 build pr` first'); return; }
      try {
        var me = p2Last.mA, pb = p2PlayerBody();
        if (!pb) { pushLine('p2 bind: no live player'); return; }
        var don = ptr(pb);
        me.add(0x98).writeU32(tlU32(don, 0x98) >>> 0);
        pushLine('p2 bind: m_iAnimVariationFlags -> 0x' + (tlU32(me, 0x98) >>> 0).toString(16));
        /* ⚠ AND THE VARIANT. m_lVariantId (+0x4c) is the engine's PART SELECTOR: a model holds
           several variants and only the objects whose SPrimObject.lVariantId matches are drawn.
           Hiro with the hat is variant 2, without it variant 1 -- so the hat is a variant of the
           character's model, not an attachable item, which is what the whole hat hunt was missing.
           Copied here because the variant is read when the render entry is built: set it
           afterwards and it needs a refresh before anything changes. */
        try {
          var varMe = tlU32(me, 0x4c) >>> 0;
          ptr(p2Last.mA).add(0x4c).writeU32(varMe);
          pushLine('p2 bind: m_lVariantId -> ' + varMe +
                   (varMe === 2 ? '  (the hat-wearing variant)' : ''));
        } catch (eVb) { pushLine('p2 bind: variant copy threw ' + eVb); }
        me.add(0x80).writeU8(don.add(0x80).readU8());
        pushLine('  m_iVisionID -> 0x' + me.add(0x80).readU8().toString(16));
        var gm = tlU32(me, 4) >>> 0, gd = tlU32(don, 4) >>> 0;
        if (gm && gd) {
          ptr(gm).add(0x54).writeU32(tlU32(ptr(gd), 0x54) >>> 0);
          pushLine('  geom +0x54 light list -> 0x' + (tlU32(ptr(gm), 0x54) >>> 0).toString(16));
        }
        if (p2Has(cmd, 'entity')) {
          me.add(0x50).writeU32(tlU32(don, 0x50) >>> 0);
          pushLine('  m_pGameEntity -> 0x' + (tlU32(me, 0x50) >>> 0).toString(16) + ' (SHARED)');
        }
      } catch (e) { pushLine('p2 bind: ' + e); }
      return;
    }
    /* MUST precede the `p2 dyn` handler further down, or that would swallow "p2 dynparent" */
    if (name === 'p2' && p2Sub(cmd, 'dynparent')) {
      /* m_iDynamicParentNr (+0x5a) is an index into a table of ZBaseGeomRoomList at
         [[0x883ff8]+0x2c], stride 28, whose element [0] is the ZROOM. Borrow the player's: our
         body is in the same room, so its room list describes ours.
         ⚠ This must run BEFORE `p2 live`: SetDynamicParent int3s once control bit 0x40000000 is
         set, and chaining AddDynamicGeom into it is WRONG (that node is not in this array). */
      if (!p2Last || !p2Last.gB) { pushLine('p2 dynparent: nothing built'); return; }
      try {
        var mgr = tlU32(0x883ff8, 0) >>> 0;
        var base = mgr ? tlU32(ptr(mgr), 0x2c) >>> 0 : 0;
        var pb2 = p2PlayerBody();
        var pg2 = pb2 ? tlU32(ptr(pb2), 4) >>> 0 : 0;
        var idx = pg2 ? ptr(pg2).add(0x5a).readU16() : 0;
        if (!base || !idx) { pushLine('p2 dynparent: no index manager / no player index'); return; }
        var ent = (base + (idx - 1) * 28) >>> 0;
        var rm = tlU32(ptr(ent), 0) >>> 0;
        pushLine('p2 dynparent: player room-list index ' + idx + ', entry holds room 0x' +
                 rm.toString(16) + ((tlU32(ptr(rm), 0) >>> 0) === 0x777e14 ? ' (a ZROOM)' : ''));
        p2Last.gB.add(0x5a).writeU16(idx);
        pushLine('  borrowed -> dynParent=' + p2Last.gB.add(0x5a).readU16());
      } catch (e) { pushLine('p2 dynparent: ' + e); }
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'live')) {
      /* a geom the engine really draws carries 0x40000000 and 0x1000 (the latter means "holds a
         draw entry" -- ReleaseDrawEntry clears exactly that bit). The tengu template's word has
         neither, so copy a DRAWN one: a live ZLNKOBJ body if there is one, else the player. */
      if (!p2Last || !p2Last.gB) { pushLine('p2 live: nothing built'); return; }
      try {
        var want = 0, src = '';
        var lst = [];
        try { lst = (globalThis.__mpActors ? globalThis.__mpActors(8) : []) || []; } catch (e) { }
        for (var i = 0; i < lst.length; i++) {
          var o = ptr(lst[i]);
          if ((tlU32(o, 0) >>> 0) !== 0x77c124) continue;
          var og = tlU32(o, 4) >>> 0;
          var oc2 = og ? tlU32(ptr(og), 0x3c) >>> 0 : 0;
          if (oc2 & 0x40000000) { want = oc2; src = 'a drawn ZLNKOBJ body ' + o; break; }
        }
        if (!want) {
          var pb3 = p2PlayerBody();
          var pg3 = pb3 ? tlU32(ptr(pb3), 4) >>> 0 : 0;
          var pc = pg3 ? tlU32(ptr(pg3), 0x3c) >>> 0 : 0;
          if (pc & 0x40000000) { want = pc; src = 'the live PLAYER geom'; }
        }
        if (!want) { pushLine('p2 live: found no geom with 0x40000000 to copy'); return; }
        if (want & 0x400) { pushLine('p2 live: refusing -- that word has bit 0x400 (validator)'); return; }
        var was = tlU32(p2Last.gB, 0x3c) >>> 0;
        p2Last.gB.add(0x3c).writeU32(want);
        pushLine('p2 live: m_lControl 0x' + was.toString(16) + ' -> 0x' + want.toString(16) +
                 '  from ' + src);
      } catch (e) { pushLine('p2 live: ' + e); }
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'follow')) {
      if (p2Has(cmd, 'off')) {
        p2Follow = null;
        pushLine('p2 follow: off (' + p2BlendN + ' clip(s), ' + p2UpdN + ' step(s), peak jump ' +
                 p2JumpMax.toFixed(1) + ')');
        return;
      }
      if (!p2Last || !p2Last.mA) { pushLine('p2 follow: nothing built -- `p2 go`'); return; }
      var ofs = p2Nums(cmd);
      if (ofs.length >= 2) p2FollowOfs = [ofs[0], 0, ofs[1]];
      p2Follow = p2Last.mA; p2BlendN = 0; p2UpdN = 0; p2LastHdr = 0; p2LastFrame = 0;
      try {
        var g0 = tlU32(p2Follow, 4) >>> 0;
        if (g0) {
          p2PrevPos = [ptr(g0).add(0x24).readFloat(), ptr(g0).add(0x28).readFloat(),
                       ptr(g0).add(0x2c).readFloat()];
        }
      } catch (e) { }
      p2JumpMax = 0;
      p2BoneBase = null;
      p2EntryBase = null;
      p2VarSettle = 90;         // no variant rebuild until `p2 go` has finished its sequence
      p2VarPending = false;
      try {
        var pbJ = p2PlayerBody();
        if (pbJ) {
          p2JumpBase = ptr(pbJ).add(P2_JUMP_OFS).readFloat();
          /* the one scan, here rather than per frame: a brief hitch while it runs */
          var ey0 = p2EntryY(ptr(pbJ));
          if (ey0 !== null) {
            p2EntryBase = ey0;
            p2JumpSrc = 'entry';
            pushLine('p2 follow: jump from the RENDER ENTRY 0x' + p2Entry.toString(16) +
                     ', standing Y ' + ey0.toFixed(2) + '  (found in ' + p2EntryMs + 'ms)');
          } else {
            p2JumpSrc = 'coli';
            pushLine('p2 follow: no render entry found (' + p2EntryMs +
                     'ms) -- falling back to the proxy, `p2 jump 2.66`');
          }
        }
      } catch (e) { }
      pushLine('p2 follow: ON for ' + p2Follow + '  offset ' + p2FollowOfs.join(', '));
      pushLine('  placement SetMatPos (slot 31), swap=' + p2Swap + ' mirror=' + p2YawFlip +
               ' yaw=' + p2YawOff);
      pushLine('  animation stepped with UpdateAnimationsAndGroundLink(-1.0) each frame,');
      pushLine('  clips mirrored from the player via SetBoneFrameBlend -> slot 101');
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'jumpsrc')) {
      p2JumpSrc = p2Has(cmd, 'coli') ? 'coli' : (p2Has(cmd, 'bone') ? 'bone' : 'entry');
      p2BoneBase = null;
      p2EntryBase = null;
      pushLine('p2 jumpsrc: ' + p2JumpSrc + (
        p2JumpSrc === 'entry'
          ? '  -- ZRenderEntry object-to-world Y, world units, no scaling'
          : (p2JumpSrc === 'bone'
             ? '  -- object-space bone Y (bone 0 reads 0.00: this source does NOT work)'
             : '  -- the cached-collision proxy x ' + p2JumpScale)));
      pushLine('  re-run `p2 follow` to re-take the standing baseline');
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'bone')) {
      var bi = p2Nums(cmd);
      if (bi.length) { p2BoneIdx = bi[0] | 0; p2BoneBase = null; }
      var pbB = p2PlayerBody();
      var yNow = pbB ? p2BoneAt(ptr(pbB), p2BoneIdx) : null;
      pushLine('p2 bone: index ' + p2BoneIdx + ', player Y now ' +
               (yNow === null ? 'UNREADABLE' : yNow.toFixed(2)) +
               (p2BoneBase === null ? '' : '  baseline ' + p2BoneBase.toFixed(2)));
      pushLine('  NOTE: these are OBJECT-space bones -- bone 0 reads 0.00 even at world X -11449,');
      pushLine('  so none of them carries the body\'s 152.84-unit travel.');
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'smooth')) {
      if (p2Has(cmd, 'off')) { p2Smooth = 0; p2SmPos = null; }
      else {
        var sv = p2Nums(cmd);
        if (sv.length) p2Smooth = sv[0];
      }
      pushLine('p2 smooth: ' + (p2Smooth > 0 ? p2Smooth : 'off') +
               '   frame ' + p2SmDt.toFixed(1) + 'ms, effective gain ' +
               (p2Smooth > 0 ? (1 - Math.pow(1 - p2Smooth, p2SmDt / P2_SM_REF_MS)).toFixed(3)
                             : '-') +
               '   (teleport snaps: ' + p2SmSnap + ')');
      pushLine('  the source updates every OTHER frame (~75Hz vs ~150fps), ~6 units a step --');
      pushLine('  measured. This eases toward it instead of hopping.');
      pushLine('  the number is a gain at ' + P2_SM_REF_MS + 'ms and is rescaled by the real');
      pushLine('  frame time, so it behaves the same at 60fps as at 150.');
      pushLine('  lower = smoother but the clone sits further BEHIND while moving; for a server');
      pushLine('  it wants to be as HIGH as the incoming update rate allows.');
      pushLine('  (the player herself has no smoothing -- the camera hides her stepping.)');
      return;
    }
    if (name === 'timestop') {
      if (p2Has(cmd, 'off')) {
        tmArmed = false;
        pushLine('timestop: off -- nothing is held, time slows as the game intends.');
        return;
      }
      if (p2Has(cmd, 'on')) { tmArmed = true; pushLine('timestop: on'); return; }
      if (p2Has(cmd, 'hunt')) {
        tmHeap = true; tmRanges = null; tmCands = null; tmScanAt = 0; tmSwept = 0;
        tmSeenLow = {}; tmLow = {}; tmSaid = 0;
        pushLine('timestop: hunting the slow-down in the heap as well as .data.');
        pushLine('  Open the ninja wheel (or cast the special), then CLOSE it, twice.');
        pushLine('  It is only held once a word has gone 1.0 -> low -> 1.0 on its own, because');
        pushLine('  writing to anything that merely went low once killed the game.');
        return;
      }
      pushLine('timestop: ' + (tmArmed ? 'on' : 'off') + ', holding ' +
               Object.keys(tmHold).length + ' word(s); ' +
               (tmCands ? tmCands.length : 0) + ' candidate(s) watched' +
               (tmHeap ? ' (.data + heap)' : ' (.data only)'));
      pushLine('  `timestop hunt` looks in the heap too -- the wheel\'s multiplier lives there,');
      pushLine('  because Set_TimeMultiplier is a member of ZSysInterface, not a static.');
      pushLine('  `timestop off` gives the slow-down back.');
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'interp')) {
      if (p2Has(cmd, 'off')) p2Interp = 0;
      else if (p2Has(cmd, 'auto')) p2Interp = -1;
      else {
        var iv = p2Nums(cmd);
        if (iv.length) p2Interp = iv[0] | 0;
      }
      var hzNow = 20;
      try { if (globalThis.__mpTickHz) hzNow = globalThis.__mpTickHz | 0; } catch (eH) { }
      pushLine('p2 interp: ' + (p2Interp === 0 ? 'off' :
               (p2InterpMs() + 'ms' + (p2Interp < 0 ? ' (auto)' : ''))) +
               '   session ' + hzNow + ' update(s)/s = ' + Math.round(1000 / hzNow) + 'ms apart');
      pushLine('  used ' + p2InterpHits + ' time(s), fell back to the newest sample ' +
               p2InterpMiss + ' time(s)');
      pushLine('  the clone is drawn where they WERE this long ago, between the two updates that');
      pushLine('  bracket that moment -- so the path is exactly theirs, just late by a fixed');
      pushLine('  amount. `p2 smooth` eases toward the NEWEST point instead, which always trails');
      pushLine('  by an amount that grows with their speed and rounds off corners.');
      pushLine('  auto = 1.5 update intervals. Lower = more responsive, but a late packet starves');
      pushLine('  it and it steps. Higher = smoother through bad network, further behind.');
      pushLine('  (`p2 interp auto` / `p2 interp 120` / `p2 interp off`)');
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'varcool')) {
      var cv2 = p2Nums(cmd);
      if (cv2.length) p2VarCoolFrames = cv2[0] | 0;
      pushLine('p2 varcool: ' + p2VarCoolFrames + ' frame(s) between variant rebuilds');
      pushLine('  lower = the clone gets the hat sooner, so it travels with the animation;');
      pushLine('  higher = fewer rebuilds, so less stutter. (`p2 varcool 4` / `p2 varcool 60`)');
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'varauto')) {
      p2VarAuto = !p2Has(cmd, 'off');
      pushLine('p2 varauto: ' + (p2VarAuto ? 'ON' : 'off') + '  (' + p2VarSwaps +
               ' rebuild(s) so far)');
      pushLine('  the clone follows the player\'s variant, so its hat appears and disappears');
      pushLine('  with yours. `p2 revar` does one by hand.');
      return;
    }
    if (name === 'timestop') {
      /* Hiro's special (a ZNinjaKujiMagicTimeWarp) and the inventory wheel both slow the game
         through one multiplier; this holds it at 1.0. Found by behaviour rather than by a guessed
         symbol address -- see tmTick. */
      if (p2Has(cmd, 'off')) {
        tmArmed = false;
        pushLine('timestop: off -- the ability and the inventory slow time again');
        return;
      }
      if (p2Has(cmd, 'on')) {
        tmArmed = true; tmCands = null; tmScanAt = 0; tmLow = {}; tmSaid = 0;
        pushLine('timestop: on -- scanning for the multiplier (a second or two),');
        pushLine('  then use the special or open the inventory once so it can catch it.');
        return;
      }
      if (p2Has(cmd, 'rescan')) {
        tmCands = null; tmScanAt = 0; tmLow = {}; tmSaid = 0; tmArmed = true;
        pushLine('timestop: rescanning .data for words resting at 1.0');
        return;
      }
      var held = [];
      for (var hk2 in tmHold) held.push('0x' + (hk2 >>> 0).toString(16));
      pushLine('timestop: ' + (tmArmed ? 'ON' : 'off') + ', watching ' +
               (tmCands === null ? '(not scanned yet)'
                                 : (tmCands.length + ' word(s)' +
                                    (tmScanAt >= 0 ? ' (still scanning)' : ''))) +
               ', holding ' + held.length);
      if (held.length) pushLine('  held at 1.0: ' + held.join(' '));
      else if (tmArmed) {
        pushLine('  nothing caught yet -- use the special or open the inventory once while it');
        pushLine('  is watching, and it will catch the multiplier while time is slowed.');
      }
      pushLine('  `timestop on` to arm, `off` to restore, `rescan` to start over.');
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'netsync')) {
      if (p2Has(cmd, 'on')) p2NetSync = true;
      else if (p2Has(cmd, 'off')) p2NetSync = false;
      pushLine('p2 netsync: ' + (p2NetSync ? 'ON' : 'off') + '   (' + p2NetSyncN +
               ' frame(s) applied, ' + p2NetSyncErr + ' refused)');
      if (p2NetSync) {
        pushLine('  the clone is put at THEIR position in the clip, not just in the same clip --');
        pushLine('  so a half-finished movement looks half-finished.');
        pushLine('  ⚠ this calls slot 104 on the clone, which this project has recorded as');
        pushLine('  crashing a hand-built body. If a copy dies, `p2 netsync off`.');
      } else {
        pushLine('  the clone starts their clip at frame zero and runs it at the right speed.');
      }
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'netitems')) {
      p2NetItems = !p2Has(cmd, 'off');
      pushLine('p2 netitems: ' + (p2NetItems ? 'ON' : 'off'));
      if (!p2NetItems) {
        pushLine('  the next net clone is built with NO duplicated items (no cloth, no sword).');
        pushLine('  both remaining crashes are engine asserts about a geom -- one cannot find it');
        pushLine('  in a list it walks, the other frees one twice -- and the items are');
        pushLine('  duplicates sharing resources with the originals. If this stops the crashing,');
        pushLine('  that is where the next work goes.');
      } else {
        pushLine('  the net clone gets the cloth, sword and sheath, as now.');
      }
      pushLine('  `p2 go` typed by hand always gets everything -- the test mode is untouched.');
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'netanim')) {
      if (p2Has(cmd, 'on')) { p2NetAnimOn = true; p2WalkDoneA = false; p2WalkSeedA = 0; }
      else if (p2Has(cmd, 'off')) p2NetAnimOn = false;
      pushLine('p2 netanim: ' + (p2NetAnimOn ? 'ON (their clips)' : 'off (your clips, mirrored)'));
      pushLine('  ' + p2KeyN + ' clip(s) keyed' + (p2WalkDoneA ? '' : ' (still walking)') +
               ';  played ' + p2NetPlayed + ', missed ' + p2NetMissed +
               ', by length ' + p2NetLenHit + ', ambiguous ' + p2NetAmbig +
               ', by index ' + p2NetIdxHit + ' (refused ' + p2NetIdxMiss + ')');
      pushLine('  anchor: mine 0x' + (p2AnchorKey >>> 0).toString(16) +
               (prS ? ('  theirs 0x' + ((prS.ak | 0) >>> 0).toString(16) +
                       (p2KeyOf[(prS.ak | 0) >>> 0] !== undefined ? ' (known here)'
                                                                  : ' (NOT known here)')) : ''));
      pushLine('  segments: ' + p2NetPlayed + ' played, ' + p2NetSegMiss +
               ' unresolvable (nothing played -- never a substituted swing)');
      pushLine('  jump clips learned: ' +
               ((p2JumpHdr[31] ? 'drawn ' : '') + (p2JumpHdr[34] ? 'sheathed' : '') || 'none') +
               ', used ' + p2NetJumpN + ' time(s)');
      pushLine('  phase (p2 netsync): ' + (p2NetSync ? 'ON' : 'off') + ', ' + p2NetSyncN +
               ' frame(s) applied, ' + p2NetSyncErr + ' refused');
      /* THE SWORD CHAIN, link by link -- any one of these breaks it silently */
      var swOwn = (p2Own && p2Own['Sword_Hiro_01']) ? p2Own['Sword_Hiro_01'] : null;
      var swBy = p2ByBone['Sword_Hiro_01'] || {};
      var prSw = (p2NetPid === null) ? null : p2NetPeer(p2NetPid);
      pushLine('  sword, mine out: captured ' + (p2PlayerSword ? 'yes' : 'NO (run p2 giveown)') +
               ', bone ' + (p2MyWBone || 'not read yet'));
      pushLine('  sword, theirs in: bone ' +
               (prSw ? ((prSw.wb | 0) || 'not reported') : 'no peer') +
               '   clone-s sword: ' + (swOwn ? ('bone ' + (swOwn.bone >>> 0)) :
                                      'NONE (built with p2 netitems off?)'));
      pushLine('  transforms captured for bone(s): ' +
               (Object.keys(swBy).join(', ') || 'none -- draw and sheathe once in this copy'));
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'netauto')) {
      p2NetAuto = !p2Has(cmd, 'off');
      p2NetAutoTries = 0;
      pushLine('p2 netauto: ' + (p2NetAuto ? 'ON' : 'off'));
      if (p2NetAuto) {
        pushLine('  a player joining gets the clone as their body with no typing, and the legacy');
        pushLine('  borrowed-actor body (a samurai) stands down.');
      } else {
        pushLine('  nothing happens on its own -- `p2 go` then `p2 netfollow <pid>` by hand.');
        try { globalThis.__mpBodiesOff = (p2NetPid !== null); } catch (eA1) { }
      }
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'netfollow')) {
      /* THE CLONE AS THE OTHER PLAYER. The session's own remote body is a placed actor beamed to
         the network position; the clone is the better body (its own ninja model, that ninja's
         animation collection, its own weapons), so point it at a peer instead of at you. */
      if (p2Has(cmd, 'off')) {
        p2NetPid = null; p2NetPrim = 0; p2SmPos = null;
        p2NetOwned = false; p2NetPlacedOnce = false;   // hand it back to the test-mode driving
        p2NetAuto = false;                   // asked for off: do not take over again by itself
        try { globalThis.__mpBodiesOff = false; } catch (eB0) { }
        pushLine('p2 netfollow: off -- the clone follows YOU again');
        return;
      }
      var peers = [];
      try {
        if (typeof globalThis.__mpPeerList === 'function') peers = globalThis.__mpPeerList() || [];
      } catch (e) { }
      var nvN = cmd.split(/\s+/)[2];
      if (!nvN) {
        pushLine('p2 netfollow <pid>   drive the clone from a session player' +
                 (p2NetPid !== null ? ('   (now: ' + p2NetPid + ', ' + p2NetSeen + ' update(s))')
                                    : ''));
        if (!peers.length) {
          pushLine('  nobody else in the session yet -- `servers` then `join N`, and have the');
          pushLine('  other copy join too.');
        } else {
          for (var pi = 0; pi < peers.length; pi++) {
            var pr = peers[pi];
            pushLine('    p2 netfollow ' + pr.pid + '   "' + pr.name + '"  model ' + pr.prim +
                     (pr.p ? ('  at ' + pr.p.map(function (v) { return v.toFixed(0); }).join(', '))
                           : '  (no position yet)'));
          }
        }
        pushLine('  `p2 netfollow off` goes back to following you.');
        return;
      }
      p2NetPid = nvN;
      p2NetPrim = 0; p2NetSeen = 0; p2SmPos = null;
      p2NetPlaceWarm = P2_NET_PLACE_WARM;
      try { globalThis.__mpBodiesOff = true; } catch (eB1) { }
      var got = p2NetPeer(p2NetPid);
      pushLine('p2 netfollow: the clone now follows player ' + p2NetPid +
               (got ? (' ("' + got.name + '", model ' + got.prim + ')') : ' -- not in the session yet'));
      pushLine('  it takes their POSITION and their NINJA from the snapshot. Facing and exact');
      pushLine('  animation clips still come from you: the mirror hooks YOUR clip calls, and the');
      pushLine('  protocol carries speed but not a clip, so that is the next piece.');
      log('p2 netfollow: pid ' + p2NetPid);
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'asplayer')) {
      p2AsPlayer = !p2Has(cmd, 'off');
      p2NinjaTries = 0; p2NinjaWant = 0;      // a fresh start gets its three tries back
      pushLine('p2 asplayer: ' + (p2AsPlayer ? 'ON' : 'off') + '   (' + p2NinjaSwaps +
               ' change(s) so far)');
      if (p2AsPlayer) {
        pushLine('  pick a ninja on the wheel and the clone is REBUILT as that ninja -- model and');
        pushLine('  animations both, since the build reads them off you. A rebuild is a blink; it');
        pushLine('  is also the only way that reliably rebinds the mesh.');
        pushLine('  for that ninja-s weapon, run `p2 giveown` once after the swap: an item can only');
        pushLine('  be duplicated once the engine has been seen attaching it.');
      } else {
        pushLine('  the clone keeps the ninja it has. `p2 be <prim>` sets one by hand.');
      }
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'be')) {
      /* THE CLONE AS A NINJA YOU NAME. Same rebuild, with the model forced instead of read off the
         player. Following is turned off, or the next tick would see the mismatch and pull it
         straight back to whoever you are. */
      var nvB = p2Nums(cmd);
      if (!nvB.length) {
        pushLine('p2 be <prim>   rebuild the clone as that model');
        pushLine('  this level-s bodies:');
        for (var bq = 0; bq < P2_BODIES.length; bq++) {
          pushLine('    p2 be ' + P2_BODIES[bq].id + '   ' + P2_BODIES[bq].bones + ' bones, ' +
                   P2_BODIES[bq].parts + ' parts' +
                   (P2_BODIES[bq].who ? ('   ' + P2_BODIES[bq].who) : ''));
        }
        pushLine('  `p2 asplayer on` goes back to following whichever ninja you select.');
        pushLine('  ⚠ a ninja DIFFERENT from yours keeps your animations: the clips are mirrored');
        pushLine('  as pointers into YOUR collection, which mean nothing in another one.');
        return;
      }
      p2GoPrim = nvB[0] | 0;
      p2AsPlayer = false;
      pushLine('p2 be: rebuilding the clone as model ' + p2GoPrim +
               '   (following your ninja is now off)');
      log('p2 be: rebuild as model ' + p2GoPrim);
      try { runCommand('p2 go'); } finally { p2GoPrim = 0; }
      return;
    }
    if (name === 'samurai') {
      /* THE LEVEL ALREADY HAS THEM, SWITCHED OFF. The file-based placement work proved what
         switching one on takes: the actor's control word carries 0x400 while it is off, primid
         3005 is the Samurai_Small skinned mesh, and the squad is what normally starts him. We
         cannot find a named controller in a live squad quickly, so the script's own switches are
         used instead -- m_bDisabled (+0x44) and m_bCanAttack (+0x13c), the offsets the prototype
         gives for CPPScript::ZSamurai and that `bodypeace` already writes. */
      var sw = cmd.split(/\s+/).slice(1);
      var sact = (sw[0] || '').toLowerCase();
      if (sact === 'off') {
        if (!samWoke.length) { pushLine('samurai: none were woken by this command'); return; }
        var nOff = 0;
        for (var si = 0; si < samWoke.length; si++) {
          try {
            var w = samWoke[si];
            var cw = tlU32(ptr(w.bg), 0x3c) >>> 0;
            ptr(w.bg).add(0x3c).writeU32((cw | 0x400) >>> 0);
            if (globalThis.__mpCalmBody) globalThis.__mpCalmBody(ptr(w.zg), true);
            nOff++;
          } catch (e) { }
        }
        samWoke = [];
        pushLine('samurai off: ' + nOff + ' switched back off');
        return;
      }
      pushLine('samurai: looking for dormant hosts...');
      worldWalkStart(function () {
        var me = worldPlayerPos() || [0, 0, 0];
        var cands = [], primTally = {};
        for (var wi = 0; wi < worldFound.length; wi++) {
          var o = worldFound[wi];
          var ctrl = worldU32(o.bg, 0x3c) >>> 0;
          if (!(ctrl & 0x400)) continue;               // already on
          var pr = worldU32(o.bg, 0x68) >>> 0;
          if (!pr) continue;
          primTally[pr] = (primTally[pr] || 0) + 1;
          if (SAM_PRIMS.indexOf(pr) < 0) continue;
          var p = worldPos(o) || [0, 0, 0];
          var dx = p[0] - me[0], dy = p[1] - me[1], dz = p[2] - me[2];
          cands.push({ o: o, zg: o.zg.toUInt32 ? (o.zg.toUInt32() >>> 0) : (o.zg >>> 0),
                       bg: o.bg.toUInt32 ? (o.bg.toUInt32() >>> 0) : (o.bg >>> 0),
                       prim: pr, d: Math.sqrt(dx * dx + dy * dy + dz * dz) });
        }
        cands.sort(function (a, b) { return a.d - b.d; });
        if (sact === 'prims') {
          var pk = Object.keys(primTally).sort(function (x, y) {
            return primTally[y] - primTally[x];
          });
          pushLine('samurai prims: dormant actor prims in this level (count x prim)');
          for (var pi = 0; pi < pk.length && pi < 16; pi++) {
            pushLine('   ' + primTally[pk[pi]] + ' x prim ' + pk[pi] +
                     (SAM_PRIMS.indexOf(pk[pi] | 0) >= 0 ? '   <-- treated as a samurai' : ''));
          }
          pushLine('  `samurai prim <id>` adds one to the samurai set for this session.');
          return;
        }
        var wantN = parseInt(sact, 10);
        if (!isFinite(wantN) || wantN <= 0) {
          pushLine('samurai: ' + cands.length + ' dormant samurai host(s) in this level' +
                   (cands.length ? ('; nearest is ' + cands[0].d.toFixed(0) + ' units away') : ''));
          pushLine('  `samurai <n>` switches on the nearest n, in a ring around you.');
          pushLine('  `samurai off` puts them back, `samurai prims` lists what else is dormant.');
          if (!cands.length) {
            pushLine('  none matched prim ' + SAM_PRIMS.join('/') + ' -- run `samurai prims`.');
          }
          return;
        }
        if (!cands.length) {
          pushLine('samurai: no dormant samurai found -- run `samurai prims` to see what is here');
          return;
        }
        if (wantN > cands.length) wantN = cands.length;
        var woke = 0;
        for (var k = 0; k < wantN; k++) {
          var c = cands[k];
          try {
            /* put him where she is: a ring, so they do not stack */
            var ang = (k / wantN) * Math.PI * 2;
            var rx = me[0] + Math.cos(ang) * 400, rz = me[2] + Math.sin(ang) * 400;
            var gp = ptr(c.bg);
            gp.add(0x24).writeFloat(rx);
            gp.add(0x28).writeFloat(me[1]);
            gp.add(0x2c).writeFloat(rz);
            /* and his GROUP, which is what the file-based placement moves -- the group's position
               IS the world position, its parents' basis swaps cancelling out */
            var par = worldU32(gp, 0x50) >>> 0;
            if (par) {
              ptr(par).add(0x24).writeFloat(rx);
              ptr(par).add(0x28).writeFloat(me[1]);
              ptr(par).add(0x2c).writeFloat(rz);
            }
            /* ⚠ CLEARING 0x400 IS ONLY THE VALIDATOR. A dormant actor has never been drawn, so
               it has NO DRAW ENTRY -- which is why four samurai switched on with m_bCanAttack=1
               and nothing appeared. This file already knows the drawn pattern, from `p2 live`:
               a geom the engine really draws carries 0x40000000 (draw me) and 0x1000 ("holds a
               draw entry", which the assigner sets itself). So clear the OFF bit, ask to be
               drawn, and then run the engine's own assigner on this geom -- the same call
               `p2 draw` makes, which takes an address. The actor's group is already in the room,
               so the entry is all that was missing. */
            var cw2 = tlU32(gp, 0x3c) >>> 0;
            gp.add(0x3c).writeU32(((cw2 & ~0x400) | 0x40000000) >>> 0);        // ON + draw me
            /* the squad normally starts him; we cannot reach a named controller quickly, so use
               the script's own switches instead */
            var said = '';
            try {
              if (globalThis.__mpCalmBody) {
                var r = globalThis.__mpCalmBody(ptr(c.zg), false);
                said = r ? (' script m_bCanAttack=' + r.canAttack) : ' (no script found)';
              }
            } catch (e1) { }
            /* and the draw entry, through the engine's assigner */
            var drawId = 0, atR = null;
            try {
              runCommand('p2 draw 0x' + c.bg.toString(16));
              drawId = gp.add(0x58).readU16();
              /* AND INTO THE ROOM'S DRAW LIST. Being in a room and being in its draw list are
                 different things -- without this the entry is recycled within a frame, which is
                 how the clone's `p2 draw` came back holding a samurai's entry pointer. */
              atR = p2AttachToRoom(c.bg);
              drawId = gp.add(0x58).readU16();
            } catch (eD) { }
            samWoke.push({ zg: c.zg, bg: c.bg });
            woke++;
            pushLine('  woke 0x' + c.zg.toString(16) + ' prim ' + c.prim + ' at ' +
                     rx.toFixed(0) + ', ' + me[1].toFixed(0) + ', ' + rz.toFixed(0) +
                     '  draw=' + drawId + (drawId ? '' : ' <<< NO ENTRY, invisible') +
                     (atR ? ('  link=0x' + atR.link.toString(16) + ' dyn=' + atR.dyn) : '') + said);
            log('samurai: woke 0x' + c.zg.toString(16) + ' prim ' + c.prim + said);
          } catch (e2) { pushLine('  one failed: ' + e2); }
        }
        pushLine('samurai: ' + woke + ' switched on (' + (cands.length - woke) + ' still dormant)');
        pushLine('  link=0x2824-ish means spliced into the room-s draw list; a self-referential');
        pushLine('  link (0x2a99...) is a list of one and stays invisible.');
        pushLine('  one that is VISIBLE but inert is the squad. `samurai off` puts them back.');
        pushLine('  ⚠ he walks the ORIGINAL level-s navmesh heights, so on custom terrain he can');
        pushLine('  walk in the air. Fine for watching aggro.');
      });
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'aggro')) {
      /* WHERE DOES A SAMURAI KEEP ITS TARGET? The gate for sharing enemies between two players.
         ZSamurai (proto, size 0x1a0) has no target of its own -- it lives in a goal or a task, and
         the neighbouring classes show both shapes: ZFollowerCloseCombatGoal +0x20
         m_pLastCloseCombatTarget is a POINTER, ZHuntBehaviourGoal +0x24 m_rTarget is a HANDLE. So
         rather than guess, find the word that currently equals the PLAYER while a samurai fights
         them: that offset is the target, and writing the clone there is the whole experiment. */
      var cls = (cmd.split(/\s+/)[2] || 'zsamurai').toLowerCase();
      var avt = worldVtableByName(cls);
      if (!avt) {
        pushLine('p2 aggro: no RTTI class matching "' + cls + '"');
        pushLine('  try `p2 aggro zsamurai`, or `world find <class>` to look for the right name.');
        return;
      }
      var pbG = p2PlayerBody() >>> 0;
      var pgG = pbG ? (tlU32(ptr(pbG), 4) >>> 0) : 0;
      var cbG = p2Follow ? (p2Follow.toUInt32() >>> 0) : 0;
      var cgG = cbG ? (tlU32(ptr(cbG), 4) >>> 0) : 0;
      var wantG = {};
      if (pbG) wantG[pbG] = 'THE PLAYER (body)';
      if (pgG) wantG[pgG] = "the player's geom";
      if (cbG) wantG[cbG] = 'THE CLONE (body)';
      if (cgG) wantG[cgG] = "the clone's geom";
      pushLine('p2 aggro: ' + cls + ' vtable 0x' + avt.toString(16) + ', scanning...');
      pushLine('  looking for player 0x' + pbG.toString(16) +
               (cbG ? ('  clone 0x' + cbG.toString(16)) : '  (no clone)'));
      worldScanStart(function () {
        pushLine('p2 aggro: ' + worldFound.length + ' ' + cls + '(s)');
        var shown = 0;
        for (var ai = 0; ai < worldFound.length && shown < 5; ai++) {
          var zo = worldFound[ai].zg;
          var zp = zo.toUInt32 ? (zo.toUInt32() >>> 0) : (zo >>> 0);
          var dis = 0, canA = 0;
          try { dis = ptr(zp).add(0x44).readU8(); } catch (e) { }
          try { canA = ptr(zp).add(0x13c).readU8(); } catch (e) { }
          var goal = tlU32(ptr(zp), 0x198) >>> 0;
          var atk = tlU32(ptr(zp), 0x190) >>> 0;
          var sq = tlU32(ptr(zp), 0xd0) >>> 0;
          var dmg = tlU32(ptr(zp), 0x140) >>> 0;
          shown++;
          pushLine('  [' + ai + '] 0x' + zp.toString(16) + '  disabled=' + dis +
                   ' canAttack=' + canA);
          pushLine('       squad 0x' + sq.toString(16) + '  lastDamageOwner 0x' +
                   dmg.toString(16) + (wantG[dmg] ? ('  <-- ' + wantG[dmg]) : ''));
          pushLine('       closeCombatGoal 0x' + goal.toString(16) +
                   '  attackTask 0x' + atk.toString(16));
          log('p2 aggro: [' + ai + '] 0x' + zp.toString(16) + ' dis=' + dis + ' canAtk=' + canA +
              ' squad 0x' + sq.toString(16) + ' dmgOwner 0x' + dmg.toString(16) +
              ' goal 0x' + goal.toString(16) + ' atkTask 0x' + atk.toString(16));
          /* SEARCH for the player (or the clone) inside the samurai and inside its goal/task.
             Whatever offset holds the player while it is fighting you is the target. */
          [[zp, 'samurai', 0x1a0], [goal, 'closeCombatGoal', 0x60], [atk, 'attackTask', 0x80]]
            .forEach(function (where) {
              var bse = where[0] >>> 0;
              if (!bse) return;
              for (var o = 0; o < where[2]; o += 4) {
                var v = 0;
                try { v = tlU32(ptr(bse), o) >>> 0; } catch (e) { continue; }
                if (!v || !wantG[v]) continue;
                var ln = '       >>> ' + where[1] + ' +0x' + o.toString(16) + ' = ' + wantG[v];
                pushLine(ln);
                log('p2 aggro:' + ln.trim());
              }
            });
        }
        pushLine('  run this WHILE a samurai is fighting you -- otherwise there is no target yet.');
        pushLine('  an offset marked THE PLAYER is the target field; writing the clone there is');
        pushLine('  the next step, and it decides whether sharing enemies is possible at all.');
      }, avt);
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'ninjas')) {
      /* WHO IS IN THIS LEVEL, by the engine's own definition of who someone is: the entity name at
         geom+0x6c, which 0x5c4a90 wildcard-matches against "*Futo_01", "*Suzume_01" and the rest to
         decide which character a body is. From the named object we get the model (geom+0x68), the
         animation collection (obj+0x88, the field `p2 build` currently borrows from the player) and
         the bone count, which is everything `p2 be <ninja>` needs. */
      pushLine('p2 ninjas: walking the level for named bodies and weapons...');
      worldWalkStart(function () {
        p2Ninjas = {}; p2NinjaItems = {};
        var bodies = [], items = [];
        for (var ni = 0; ni < worldFound.length; ni++) {
          var no = worldFound[ni];
          var nm = p2GeomName(no.bg);
          if (!nm) continue;
          var zgN = no.zg.toUInt32 ? (no.zg.toUInt32() >>> 0) : (no.zg >>> 0);
          var bgN = no.bg.toUInt32 ? (no.bg.toUInt32() >>> 0) : (no.bg >>> 0);
          var rec = { name: nm, zg: zgN, bg: bgN, cls: worldLabel(no),
                      prim: worldU32(no.bg, 0x68) >>> 0,
                      coll: worldU32(no.zg, 0x88) >>> 0,
                      tn: worldU32(no.zg, 0x94) >>> 0, bones: 0 };
          var bmN = worldU32(no.zg, 0x9c) >>> 0;
          if (bmN) { try { rec.bones = ptr(bmN).add(0x10).readU16() >>> 0; } catch (e) { } }
          if (/^(Hero|Ninja|Futo|Suzume|Kunoichi|Tora|Sniper)_\d+$/i.test(nm)) {
            var key = nm.toLowerCase().replace(/_\d+$/, '');
            /* keep the richest one per character: a body with a collection beats a bare marker */
            var had = p2Ninjas[key];
            if (!had || (rec.coll && !had.coll) || (rec.prim && !had.prim)) p2Ninjas[key] = rec;
            bodies.push(rec);
          } else if (/(Hammer|Spear|Bow|Shuriken|Blowpipe|Sword|Sheath|Claw|Staff|Arrow)/i
                     .test(nm)) {
            p2NinjaItems[nm.toLowerCase()] = rec;
            items.push(rec);
          }
        }
        bodies.sort(function (a, b) { return a.name < b.name ? -1 : 1; });
        items.sort(function (a, b) { return a.name < b.name ? -1 : 1; });
        pushLine('p2 ninjas: ' + bodies.length + ' named body/bodies, ' + items.length +
                 ' weapon(s), out of ' + worldFound.length + ' objects');
        for (var bi = 0; bi < bodies.length && bi < 14; bi++) {
          var b = bodies[bi];
          pushLine('  ' + b.name + '   prim ' + b.prim + '   bones ' + b.bones +
                   '   coll 0x' + b.coll.toString(16) + '   ' + b.cls);
          log('p2 ninjas: body ' + b.name + ' obj 0x' + b.zg.toString(16) + ' geom 0x' +
              b.bg.toString(16) + ' prim ' + b.prim + ' bones ' + b.bones + ' coll 0x' +
              b.coll.toString(16) + ' tn 0x' + b.tn.toString(16) + ' class ' + b.cls);
        }
        if (items.length) pushLine('  weapons:');
        for (var ii = 0; ii < items.length && ii < 16; ii++) {
          var it = items[ii];
          pushLine('    ' + it.name + '   prim ' + it.prim + '   ' + it.cls);
          log('p2 ninjas: item ' + it.name + ' obj 0x' + it.zg.toString(16) + ' prim ' +
              it.prim + ' class ' + it.cls);
        }
        if (!bodies.length) {
          pushLine('  nothing named matched. The names come from geom+0x6c, so either the walk ran');
          pushLine('  before the level finished loading, or these entities are not ZGEOM-shaped.');
        } else {
          pushLine('  each body above gives a model AND its own animation collection -- which is');
          pushLine('  what makes the clone animate as ITS ninja instead of as you.');
        }
      });
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'prim')) {
      /* Switch the clone's MODEL. Same shape as `p2 revar`: a geom's prim is read when the draw
         entry's data is built, which is why the author's tengu swap "only changed when on screen again" --
         walking out of view and back is what forced the rebuild. Here it is forced on demand.
         The only legal value is a PTOBJECTHEADER prim. P2_BODIES holds the ones this level
         actually has; anything else needs `force` and may well fault. */
      var cbP = p2Follow ? (p2Follow.toUInt32() >>> 0) : 0;
      if (!cbP) { pushLine('p2 prim: no clone -- `p2 go` first'); return; }
      var gP = tlU32(ptr(cbP), 4) >>> 0;
      if (!gP) { pushLine('p2 prim: the clone has no geom'); return; }
      var pbP = p2PlayerBody() >>> 0;
      var pgP = pbP ? (tlU32(ptr(pbP), 4) >>> 0) : 0;
      var nvP = p2Nums(cmd);
      if (!nvP.length) {
        pushLine('p2 prim: clone ' + (tlU32(ptr(gP), 0x68) >>> 0) +
                 '   player ' + (pgP ? (tlU32(ptr(pgP), 0x68) >>> 0) : '?'));
        var skelL = p2CloneBones();
        var eL = p2EntryBones(gP);
        var drawL = 0;
        try { drawL = ptr(gP).add(0x58).readU16(); } catch (e) { }
        pushLine('  the clone drives ' + skelL + ' bone(s); draw id ' + drawL +
                 (eL ? ('  entry m_lPrim ' + eL.prim + ', ' + eL.bones + ' bone slot(s)')
                     : '  NO ENTRY'));
        pushLine('  the bodies this level carries:');
        for (var bi = 0; bi < P2_BODIES.length; bi++) {
          var bd = P2_BODIES[bi];
          pushLine('    p2 prim ' + bd.id + '   ' + bd.bones + ' bones, ' + bd.parts + ' parts' +
                   (bd.who ? ('   ' + bd.who) : ''));
        }
        pushLine('  the swap hides the body, writes the model and shows it again -- the way the');
        pushLine('  old multiplayer code did it, because rebuilding the entry alone does not');
        pushLine('  rebind the mesh. Run this again after a swap: entry m_lPrim above should be');
        pushLine('  the model you asked for, and it tells us if the id does not stick.');
        return;
      }
      var wantP = nvP[0] | 0;
      var knownP = null;
      for (var bk = 0; bk < P2_BODIES.length; bk++) {
        if (P2_BODIES[bk].id === wantP) { knownP = P2_BODIES[bk]; break; }
      }
      /* ⚠ THE BONE COUNT NEEDS NO GATE -- the gate that was here was wrong. m_lNumActiveBones
         FOLLOWS the prim: measured 57 -> 59 -> 66 as the model changed, in step with the entry's
         own allocation, so the model and the skeleton never disagree. It had begun refusing the
         way back to Hiro, which gave the game away. The 5205 crash was the attached items holding
         matrices from the old bone block (p2DetachOwned now takes them off first). */
      if (!knownP && !p2Has(cmd, 'force')) {
        pushLine('p2 prim: ' + wantP + ' is not one of this level-s bodies.');
        pushLine('  `p2 prim` on its own lists them. 4780 was not a model at all -- it is just');
        pushLine('  the chunk after Hiro-s -- and writing it faulted the renderer.');
        pushLine('  `p2 prim ' + wantP + ' force` tries it anyway (the old model goes back if the');
        pushLine('  renderer refuses, but a bad prim can still fault).');
        return;
      }
      try {
        var gpP = ptr(gP);
        var hadP = tlU32(gpP, 0x68) >>> 0;
        if (hadP === (wantP >>> 0)) {
          pushLine('p2 prim: the clone already wears ' + wantP);
          return;
        }
        var reP = p2PrimSwap(gpP, wantP, 'p2 prim');
        if (reP.entry) {
          pushLine('p2 prim: ' + hadP + ' -> ' + wantP + '   draw entry ' + reP.was + ' -> ' +
                   reP.entry + (reP.items ? ('; ' + reP.items + ' item(s) re-attached') : ''));
          if (knownP && knownP.bones !== 57) {
            pushLine('  (' + knownP.bones + '-bone model on Hiro-s 57-bone skeleton -- look for' +
                     ' bent or stretched parts)');
          }
        } else {
          /* the assigner declined. The geom MUST NOT be left holding it: last time that faulted
             the renderer one frame later (pc=0x484a93, edi=the prim). */
          var backP = p2PrimSwap(gpP, hadP, 'p2 prim restore');
          pushLine('p2 prim: the renderer refused ' + wantP + ' -- put ' + hadP + ' back (entry ' +
                   backP.entry + ').');
          pushLine('  so that prim is not a body the renderer can build; it is not a candidate.');
          log('p2 prim: assigner refused ' + wantP + ', restored ' + hadP +
              ', entry ' + backP.entry);
        }
      } catch (eP) {
        pushLine('p2 prim: ' + eP);
        log('p2 prim threw: ' + eP);
      }
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'revar')) {
      /* Set the variant and REBUILD the draw entry, because the variant is read when the entry's
         draw data is built. Without the rebuild the change only shows after something takes the
         clone out of view and back (closing and reopening the window). */
      var cbR = p2Follow ? (p2Follow.toUInt32() >>> 0) : 0;
      if (!cbR) { pushLine('p2 revar: no clone -- `p2 go` first'); return; }
      var pbR = p2PlayerBody() >>> 0;
      var nvR = p2Nums(cmd);
      var wantR = nvR.length ? (nvR[0] | 0) : (pbR ? (tlU32(ptr(pbR), 0x4c) >>> 0) : 1);
      var gR = tlU32(ptr(cbR), 4) >>> 0;
      if (!gR) { pushLine('p2 revar: the clone has no geom'); return; }
      try {
        ptr(cbR).add(0x4c).writeU32(wantR >>> 0);
        /* m_iAnimVariationFlags too: the player carries 0x1020 with the hat on, 0x20 without */
        if (pbR) ptr(cbR).add(0x98).writeU32(tlU32(ptr(pbR), 0x98) >>> 0);
        pushLine('p2 revar: variant -> ' + wantR +
                 (pbR ? ('  (player ' + (tlU32(ptr(pbR), 0x4c) >>> 0) + ')') : ''));
        /* drop the entry: the assigner returns the existing one unless the id is cleared */
        var gpR = ptr(gR);
        var oldId = gpR.add(0x58).readU16();
        gpR.add(0x58).writeU16(0);
        var ctR = tlU32(gpR, 0x3c) >>> 0;
        if (ctR & 0x1000) gpR.add(0x3c).writeU32((ctR & ~0x1000) >>> 0);
        pushLine('  dropped draw entry ' + oldId + ' -- re-granting');
        log('p2 revar: variant ' + wantR + ', dropped entry ' + oldId);
        p2VariantKeep = wantR & 0xff;      // hold the entry byte while the new entry settles
        runCommand('p2 draw');
        runCommand('p2 attach fresh');
        var reN = p2ReattachOwned('p2 revar');
        pushLine('p2 revar: done -- hat variant applied' +
                 (reN ? ('; ' + reN + ' item(s) re-attached') : ''));
      } catch (eR) {
        pushLine('p2 revar: ' + eR);
        log('p2 revar threw: ' + eR);
      }
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'variant')) {
      /* THE PART SELECTOR. A model carries several variants and the engine draws the objects whose
         lVariantId matches (SPrimObject +0x0f); ZLNKOBJ keeps the body's at +0x4c and the render
         entry its own at +0x06. With the hat on the player is variant 2, the clone variant 1 --
         which is why nothing aimed at the hat ITEM ever worked: the hat is a variant of the
         CHARACTER's model. */
      var cbV2 = p2Follow ? (p2Follow.toUInt32() >>> 0) : 0;
      if (!cbV2) { pushLine('p2 variant: no clone -- `p2 go` first'); return; }
      var pbV2 = p2PlayerBody() >>> 0;
      var cgV2 = tlU32(ptr(cbV2), 4) >>> 0;
      var ceV2 = p2EntryByDrawId(cgV2), peV2 = pbV2 ? p2EntryByDrawId(tlU32(ptr(pbV2), 4) >>> 0) : 0;
      if (p2Has(cmd, 'off')) {
        p2VariantKeep = -1;
        pushLine('p2 variant: no longer held (object field left as it is)');
        return;
      }
      var nv3 = p2Nums(cmd);
      if (!nv3.length) {
        pushLine('p2 variant: clone obj ' + (tlU32(ptr(cbV2), 0x4c) >>> 0) +
                 '  entry ' + (ceV2 ? ptr(ceV2).add(0x06).readU8() : '?'));
        pushLine('            player obj ' + (pbV2 ? (tlU32(ptr(pbV2), 0x4c) >>> 0) : '?') +
                 '  entry ' + (peV2 ? ptr(peV2).add(0x06).readU8() : '?'));
        pushLine('  `p2 variant 2` = the hat-wearing variant; `p2 variant 1` = without.');
        return;
      }
      var want2 = nv3[0] | 0;
      var had2 = tlU32(ptr(cbV2), 0x4c) >>> 0;
      try { ptr(cbV2).add(0x4c).writeU32(want2 >>> 0); } catch (e) { }
      if (ceV2) { try { ptr(ceV2).add(0x06).writeU8(want2 & 0xff); } catch (e) { } }
      p2VariantKeep = want2 & 0xff;
      pushLine('p2 variant: clone ' + had2 + ' -> ' + (tlU32(ptr(cbV2), 0x4c) >>> 0) +
               '  (entry byte held at ' + p2VariantKeep + ' every frame)');
      log('p2 variant: clone m_lVariantId ' + had2 + ' -> ' + want2 +
          ', entry +0x06 held at ' + p2VariantKeep);
      pushLine('  look at the clone. `p2 variant 1` to go back, `p2 variant off` to stop holding.');
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'varflags')) {
      /* ZLNKOBJ +0x98 m_iAnimVariationFlags selects which model parts a body draws: a clone built
         while the player wore the hat got 0x1020 and drew two parts FEWER than one built with
         0x20 (`p2 parts`, both censuses). Neighbours, presumably what the flags index into:
         +0x8c m_AnimVariations (ZAnimVariationBuffer), +0x94 m_TemplateNames. */
      var cbV = p2Follow ? (p2Follow.toUInt32() >>> 0) : 0;
      if (!cbV) { pushLine('p2 varflags: no clone -- `p2 go` first'); return; }
      var pbV = p2PlayerBody() >>> 0;
      var hv2 = String(cmd).toLowerCase().match(/0x[0-9a-f]+/);
      if (hv2) {
        var want = parseInt(hv2[0], 16) >>> 0;
        var had = tlU32(ptr(cbV), 0x98) >>> 0;
        ptr(cbV).add(0x98).writeU32(want);
        pushLine('p2 varflags: clone 0x' + had.toString(16) + ' -> 0x' +
                 (tlU32(ptr(cbV), 0x98) >>> 0).toString(16));
        log('p2 varflags: clone m_iAnimVariationFlags 0x' + had.toString(16) + ' -> 0x' +
            want.toString(16));
        pushLine('  look at the clone. `p2 parts` twice to count its draws again.');
        return;
      }
      pushLine('p2 varflags: clone 0x' + (tlU32(ptr(cbV), 0x98) >>> 0).toString(16) +
               '   player 0x' + (pbV ? (tlU32(ptr(pbV), 0x98) >>> 0).toString(16) : '?'));
      pushLine('  clone  variations 0x' + (tlU32(ptr(cbV), 0x8c) >>> 0).toString(16) +
               '  templates 0x' + (tlU32(ptr(cbV), 0x94) >>> 0).toString(16) +
               '  variantId 0x' + (tlU32(ptr(cbV), 0x4c) >>> 0).toString(16));
      if (pbV) {
        pushLine('  player variations 0x' + (tlU32(ptr(pbV), 0x8c) >>> 0).toString(16) +
                 '  templates 0x' + (tlU32(ptr(pbV), 0x94) >>> 0).toString(16) +
                 '  variantId 0x' + (tlU32(ptr(pbV), 0x4c) >>> 0).toString(16));
      }
      pushLine('  set with `p2 varflags 0x1020` (hat on) / `0x20` (hat off) / `0x1000`');
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'hatcaller2')) {
      /* The engine's draw wrapper at 0x48f290: its returnAddress is the routine that decided to
         emit this part. Hooking the DEVICE's DrawIndexedPrimitive could only name the wrapper. */
      if (!p2Caller2Hooked) {
        try {
          Interceptor.attach(ptr(dcva(0x48f290)), { onEnter: function (a) {
            try {
              if (p2Caller2N <= 0) return;
              var sp = this.context.esp;
              var nv = sp.add(0x10).readU32() >>> 0;      // arg4 NumVertices
              var pc = sp.add(0x18).readU32() >>> 0;      // arg6 primCount
              if (nv !== 36 && nv !== 32 && nv !== 834) return;
              var ra = this.returnAddress;
              var key = nv + '@' + ra;
              if (p2Caller2Seen[key]) return;
              p2Caller2Seen[key] = 1;
              p2Caller2N--;
              var m = Process.findModuleByName('ninja.exe');
              var rel = m ? ('ninja.exe+0x' + ra.sub(m.base).toString(16) + '  va 0x' +
                             ra.sub(m.base).add(0x400000).toString(16)) : ('' + ra);
              log('p2 hatcaller2: nv=' + nv + ' pc=' + pc + '  this=' + this.context.ecx +
                  '  caller -> ' + rel);
            } catch (e) { }
          }});
          p2Caller2Hooked = 1;
        } catch (eC2) { pushLine('p2 hatcaller2: cannot hook 0x48f290: ' + eC2); return; }
      }
      var c2 = p2Nums(cmd);
      p2Caller2N = c2.length ? (c2[0] | 0) : 16;
      p2Caller2Seen = {};
      pushLine('p2 hatcaller2: capturing up to ' + p2Caller2N + ' distinct callers');
      pushLine('  nv 36 + 32 (hat dome/brim) and nv 834 (the body, for contrast).');
      pushLine('  stand a moment with the clone beside you, then say done.');
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'hatcaller')) {
      /* Who draws the hat? A direct Interceptor on DrawIndexedPrimitive gives an EXACT
         this.returnAddress -- the caller that decided to emit (36,18) / (32,16). A backtrace
         would not: this build is FPO and stack walks return stale garbage (the parked
         sword-attach work learned that the expensive way). */
      if (!p2CallerHooked) {
        if (!S.dev) { pushLine('p2 hatcaller: no D3D device yet'); return; }
        try {
          var vtC = S.dev.readPointer();
          Interceptor.attach(vtC.add(82 * PS).readPointer(), { onEnter: function (a) {
            try {
              if (p2CallerN <= 0) return;
              var nv = a[4].toInt32(), pc = a[6].toInt32();
              if (p2CallerWant.indexOf(nv) < 0) return;
              var ra = this.returnAddress;
              var key = nv + ',' + pc + '@' + ra;
              if (p2CallerSeen[key]) return;
              p2CallerSeen[key] = 1;
              p2CallerN--;
              var m = Process.findModuleByName('ninja.exe');
              var rel = m ? ('ninja.exe+0x' + ra.sub(m.base).toString(16) +
                             '  (va 0x' + ra.sub(m.base).add(0x400000).toString(16) + ')')
                          : '' + ra;
              log('p2 hatcaller: nv=' + nv + ' pc=' + pc + '  return -> ' + rel);
            } catch (e) { }
          }});
          p2CallerHooked = 1;
        } catch (eC) { pushLine('p2 hatcaller: cannot hook: ' + eC); return; }
      }
      var cv = p2Nums(cmd);
      p2CallerN = cv.length ? (cv[0] | 0) : 12;
      p2CallerSeen = {};
      pushLine('p2 hatcaller: capturing up to ' + p2CallerN + ' distinct callers of the hat draws');
      pushLine('  (nv 36 and nv 32 -- the dome and brim). Stand with the clone beside you a');
      pushLine('  moment, then say done; the addresses go to the launcher log.');
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'hatbits')) {
      /* entry+0x80 gates which model parts the character draws: player 0xd8 vs clone 0x48, two
         extra bits against the two missing draws (hat dome + brim). Written per frame because the
         draw entry is re-granted; kept off `p2 go` because writing a render entry is a real risk. */
      if (p2Has(cmd, 'off')) {
        p2HatBits = false;
        if (p2HatBitsWas >= 0 && p2Follow) {
          try {
            var ceR2 = p2EntryByDrawId(tlU32(p2Follow, 4) >>> 0);
            if (ceR2) ptr(ceR2).add(P2_INST_MASK).writeU32(p2HatBitsWas >>> 0);
            pushLine('p2 hatbits: off, restored 0x' + (p2HatBitsWas >>> 0).toString(16));
          } catch (e) { pushLine('p2 hatbits: off (restore threw ' + e + ')'); }
        } else { pushLine('p2 hatbits: off'); }
        p2HatBitsWas = -1;
        return;
      }
      var mv = p2Nums(cmd);
      if (mv.length) {
        P2_INST_MASK = mv[0] | 0;
        pushLine('p2 hatbits: watching entry+0x' + P2_INST_MASK.toString(16) + ' instead');
      }
      p2HatBits = true;
      var pbB2 = p2PlayerBody();
      var peB2 = pbB2 ? p2EntryByDrawId(tlU32(ptr(pbB2), 4) >>> 0) : 0;
      var ceB2 = p2Follow ? p2EntryByDrawId(tlU32(p2Follow, 4) >>> 0) : 0;
      pushLine('p2 hatbits: ON -- copying entry+0x' + P2_INST_MASK.toString(16) +
               ' every frame' + (p2HatBitsN ? ('  (' + p2HatBitsN + ' writes so far)') : ''));
      if (peB2 && ceB2) {
        pushLine('  player 0x' + (tlU32(ptr(peB2), P2_INST_MASK) >>> 0).toString(16) +
                 '   clone 0x' + (tlU32(ptr(ceB2), P2_INST_MASK) >>> 0).toString(16));
      }
      pushLine('  `p2 hatbits off` stops and restores. `p2 hatbits 0x7c` to try another offset.');
      log('p2 hatbits: ON at entry+0x' + P2_INST_MASK.toString(16));
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'instances')) {
      /* The hat is two skinned chunks of the character's model that only the player draws
         (`p2 parts`: 36,18 and 32,16 once per frame). The entries agree on prim, variant, hidden
         bones, LOD table and instance COUNT (6 each) -- so look inside the instance arrays. */
      var pbI = p2PlayerBody() >>> 0;
      var cbI = p2Follow ? (p2Follow.toUInt32() >>> 0) : 0;
      if (!pbI || !cbI) { pushLine('p2 instances: need both bodies -- `p2 go` first'); return; }
      var pgI = tlU32(ptr(pbI), 4) >>> 0, cgI = tlU32(ptr(cbI), 4) >>> 0;
      var peI = p2EntryByDrawId(pgI), ceI = p2EntryByDrawId(cgI);
      if (!peI || !ceI) { pushLine('p2 instances: one body has no entry'); return; }
      function hdr(label, ent) {
        var e = ptr(ent);
        var line = label + ' entry 0x' + ent.toString(16) +
                   '  nInst ' + e.add(0x0e).readU16() +
                   '  pInst 0x' + (tlU32(e, 0x88) >>> 0).toString(16) +
                   '  lodTable 0x' + (tlU32(e, 0xa0) >>> 0).toString(16) +
                   '  prim ' + (tlU32(e, 0xa8) >>> 0) +
                   '  hidden 0x' + (tlU32(e, 0x70) >>> 0).toString(16) +
                   '  lodAct ' + e.add(0x04).readU8() + '/' + e.add(0x05).readU8() +
                   '  avail ' + e.add(0xc8).readU8();
        pushLine('  ' + line);
        log('p2 instances: ' + line);
      }
      hdr('PLAYER', peI);
      hdr('CLONE ', ceI);
      /* the 16-byte inline instance table on the entry itself (+0x78), then the heap array */
      function words(label, base, off, n) {
        var out = [];
        for (var i = 0; i < n; i++) {
          out.push(('00000000' + (tlU32(ptr(base), off + i * 4) >>> 0).toString(16)).slice(-8));
        }
        var line = label + ' +0x' + off.toString(16) + ': ' + out.join(' ');
        pushLine('    ' + line);
        log('p2 instances: ' + line);
      }
      words('PLAYER table', peI, 0x78, 4);
      words('CLONE  table', ceI, 0x78, 4);
      var pi = tlU32(ptr(peI), 0x88) >>> 0, ci = tlU32(ptr(ceI), 0x88) >>> 0;
      if (pi && ci) {
        /* raw words from each instance array, and only the offsets that DIFFER, so the one thing
           that is not the same between the two bodies stands out */
        var diffs = 0;
        for (var w = 0; w < 64; w++) {
          var a = tlU32(ptr(pi), w * 4) >>> 0, b = tlU32(ptr(ci), w * 4) >>> 0;
          if (a !== b) {
            if (diffs < 24) {
              var dl = '    inst +0x' + (w * 4).toString(16) + ': player 0x' + a.toString(16) +
                       '  clone 0x' + b.toString(16);
              pushLine(dl);
              log('p2 instances:' + dl.trim());
            }
            diffs++;
          }
        }
        pushLine('  ' + diffs + ' of 64 words differ in the instance arrays');
        log('p2 instances: ' + diffs + '/64 instance words differ');
      } else {
        pushLine('  one of the instance pointers is null (player 0x' + pi.toString(16) +
                 ', clone 0x' + ci.toString(16) + ')');
      }
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'parts')) {
      /* Count draw signatures per frame. Same model on both bodies, so: twice a frame = drawn for
         the player AND the clone; once a frame = drawn for the player only -> a part the clone is
         missing, which is what the hat should look like. */
      if (!p2PartsOn && !p2PartsFrames) {
        if (!p2PartsInstall()) { pushLine('p2 parts: no D3D device yet'); return; }
        p2PartsCur = {}; p2PartsTot = {}; p2PartsFrames = 0;
        var pv2 = p2Nums(cmd);
        p2PartsOn = pv2.length ? (pv2[0] | 0) : 120;
        pushLine('p2 parts: counting draw signatures for ' + p2PartsOn + ' frames.');
        pushLine('  stand still with the clone beside you, then run `p2 parts` again.');
        return;
      }
      if (p2PartsOn) { pushLine('p2 parts: still counting (' + p2PartsOn + ' frames left)'); return; }
      var once = [], twice = [], other = [];
      for (var k in p2PartsTot) {
        var h = p2PartsTot[k], best = 0, bestN = 0;
        for (var n in h) { if (h[n] > best) { best = h[n]; bestN = n | 0; } }
        var row = k + '  x' + bestN + '/frame (' + best + ' frames)';
        if (bestN === 1) once.push(row);
        else if (bestN === 2) twice.push(row);
        else other.push(row);
      }
      pushLine('p2 parts: ' + p2PartsFrames + ' frames; ' + twice.length + ' signature(s) drawn ' +
               'twice, ' + once.length + ' once, ' + other.length + ' other');
      log('p2 parts: ' + p2PartsFrames + ' frames, twice=' + twice.length + ' once=' +
          once.length + ' other=' + other.length);
      pushLine('  ONCE per frame = player only -> the clone is missing these:');
      for (var i1 = 0; i1 < once.length && i1 < 14; i1++) {
        pushLine('    ' + once[i1]);
        log('p2 parts ONCE: ' + once[i1]);
      }
      pushLine('  TWICE per frame = both bodies draw it:');
      for (var i2 = 0; i2 < twice.length && i2 < 14; i2++) {
        pushLine('    ' + twice[i2]);
        log('p2 parts TWICE: ' + twice[i2]);
      }
      for (var i3 = 0; i3 < other.length && i3 < 8; i3++) log('p2 parts OTHER: ' + other[i3]);
      p2PartsFrames = 0;
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'attachtable')) {
      /* The clone's own ZBoneModifyBase attach table, entry by entry, with the HANDLE each one
         stores. A character's draw resolves those handles; an entry whose handle does not resolve
         is skipped, and the attach that created it still returned true. Our visible items and the
         invisible hat sit in this same table, so a handle that differs is the answer. */
      var cbT = p2Follow ? (p2Follow.toUInt32() >>> 0) : 0;
      if (!cbT) { pushLine('p2 attachtable: no clone -- `p2 go` first'); return; }
      function dump(label, body) {
        var bm = tlU32(ptr(body), 0x9c) >>> 0;
        if (!bm) { pushLine('  ' + label + ': no bone-modify block'); return; }
        var n = tlU32(ptr(bm), 0x14) >>> 0;
        pushLine('  ' + label + '  ZBoneModifyBase 0x' + bm.toString(16) + '  ' + n + ' entr' +
                 (n === 1 ? 'y' : 'ies'));
        log('p2 attachtable: ' + label + ' ' + n + ' entries');
        for (var i = 0; i < n && i < 12; i++) {
          var e = ptr(bm).add(0x18 + i * 0x38);
          var h = tlU32(e, 0) >>> 0, b = tlU32(e, 4) >>> 0;
          var line = '    slot ' + i + '  handle 0x' + h.toString(16) + '  bone ' + b +
                     '  offset ' + e.add(0x2c).readFloat().toFixed(2) + ', ' +
                     e.add(0x30).readFloat().toFixed(2) + ', ' +
                     e.add(0x34).readFloat().toFixed(2) +
                     (h ? '' : '   <<< HANDLE 0 -- nothing to resolve, never drawn');
          pushLine(line);
          log('p2 attachtable: ' + line.trim());
        }
      }
      dump('CLONE ', ptr(cbT));
      var pbT2 = p2PlayerBody();
      if (pbT2) dump('PLAYER', ptr(pbT2));
      /* which of our duplicates is which, so a handle can be tied to a name */
      if (p2Own) {
        for (var nt in p2Own) {
          if (p2Own[nt] && p2Own[nt].geom) {
            var ln = '    ours "' + nt + '" geom 0x' + p2Own[nt].geom.toString(16) +
                     ' bone ' + p2Own[nt].bone;
            pushLine(ln);
            log('p2 attachtable: ' + ln.trim());
          }
        }
      }
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'hatdup')) {
      /* Re-duplicate the hat through a CHOSEN slot. The cloth only became visible through slot 78
         (Duplicate); the hat took slot 79 (DuplicateInit) and 78 was never tried because 79
         succeeded. Since a worn, visible hat geom is indistinguishable from our invisible one
         (draw 0, no entry, prim 0, same ctrl), the difference is likely whether the duplicate
         OWNER is registered where the engine draws items -- i.e. the duplication path. */
      var dv = p2Nums(cmd);
      var slotWant = dv.length ? (dv[0] | 0) : 78;
      if (slotWant !== 78 && slotWant !== 79) {
        pushLine('p2 hatdup: use `p2 hatdup 78` or `p2 hatdup 79`'); return;
      }
      var cbH = p2Follow ? (p2Follow.toUInt32() >>> 0) : 0;
      if (!cbH) { pushLine('p2 hatdup: no clone -- `p2 go` first'); return; }
      var recH = null;
      for (var rh = 0; rh < p2MyAttaches.length; rh++) {
        if (p2MyAttaches[rh].name === 'Hat_Hiro_01' && p2MyAttaches[rh].geom) {
          recH = p2MyAttaches[rh];
        }
      }
      if (!recH) {
        pushLine('p2 hatdup: no hat captured -- put the hat on once first'); return;
      }
      /* let go of the one we have: detach it and forget it, so giveown will build a new one */
      try {
        var hadH = p2Own && p2Own['Hat_Hiro_01'];
        if (hadH && hadH.geom) {
          if (!p2DetFn) {
            p2DetFn = new NativeFunction(ptr(0x77c124).add(123 * PS).readPointer(),
                                         'void', ['pointer', 'pointer', 'uint'], 'thiscall');
          }
          p2DetFn(p2Follow, ptr(hadH.geom), hadH.bone >>> 0);
          pushLine('p2 hatdup: detached the previous hat (geom 0x' +
                   hadH.geom.toString(16) + ')');
          delete p2Own['Hat_Hiro_01'];
        }
      } catch (eDh) { pushLine('p2 hatdup: detach threw ' + eDh); }
      p2HatSlot = slotWant;
      pushLine('p2 hatdup: next `p2 giveown` builds the hat with slot ' + slotWant +
               ' -- run `p2 giveown` now');
      log('p2 hatdup: hat duplication slot forced to ' + slotWant);
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'hatshow')) {
      /* The control state the ENGINE itself uses for a worn hat, captured by `p2 hatwatch`:
             resting 0x3144482  ->  WORN 0x3344082   (0x200000 set, 0x400 cleared, together)
         0x3344082 is also exactly the sword's ctrl, and sword/sheath/cloth all carry 0x200000, so
         this is a normal state for an attached item geom.
         Deliberately NOT part of `p2 go`: writing control bits has crashed the game twice, and
         `p2 go` carries the whole second player. Two bits, one geom, nothing else. */
      var ownH = p2Own && p2Own['Hat_Hiro_01'];
      if (!ownH || !ownH.geom) {
        pushLine('p2 hatshow: the clone has no hat duplicate yet.');
        pushLine('  put the hat on once (it attaches on USE), then `p2 giveown`, then this.');
        return;
      }
      try {
        var hgS = ptr(ownH.geom);
        var before = tlU32(hgS, 0x3c) >>> 0;
        var want;
        if (p2Has(cmd, 'off')) {
          want = ((before & ~0x200000) | 0x400) >>> 0;        // back to the resting pattern
        } else {
          want = ((before | 0x200000) & ~0x400) >>> 0;        // the engine's worn pattern
        }
        hgS.add(0x3c).writeU32(want);
        var after = tlU32(hgS, 0x3c) >>> 0;
        pushLine('p2 hatshow: geom 0x' + ownH.geom.toString(16) + '  ctrl 0x' +
                 before.toString(16) + ' -> 0x' + after.toString(16));
        pushLine('  (the engine uses 0x3344082 while the hat is worn; the sword sits at the same');
        pushLine('   value. `p2 hatshow off` restores the resting pattern.)');
        log('p2 hatshow: hat geom 0x' + ownH.geom.toString(16) + ' ctrl 0x' +
            before.toString(16) + ' -> 0x' + after.toString(16));
      } catch (eS) {
        pushLine('p2 hatshow: ' + eS);
        log('p2 hatshow threw: ' + eS);
      }
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'hatwatch')) {
      /* READ-ONLY. Sample the PLAYER's own hat geom across the equip transition and log only what
         CHANGES, so whatever the engine flips to make it draw is the only thing in the log. */
      var hv = p2Nums(cmd);
      p2HatWatchN = hv.length ? (hv[0] | 0) : 900;
      p2HatGeom = 0;
      for (var hw = 0; hw < p2HatAttaches.length; hw++) {
        if (p2HatAttaches[hw].geom) p2HatGeom = p2HatAttaches[hw].geom;
      }
      if (!p2HatGeom) {
        pushLine('p2 hatwatch: no hat captured yet -- the hat attaches on USE, so put it on once');
        pushLine('  first, then run this and put it on again while it records');
        return;
      }
      p2HatLast = '';
      pushLine('p2 hatwatch: watching hat geom 0x' + p2HatGeom.toString(16) + ' for ' +
               p2HatWatchN + ' frames. PUT THE HAT ON AND TAKE IT OFF while it records.');
      pushLine('  nothing is written -- only changes are logged.');
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'owned')) {
      /* every line also to the launcher log: this readout is long */
      function oL(t) { pushLine(t); try { log(t); } catch (e) { } }
      if (!p2Own) { oL('p2 owned: nothing duplicated yet -- `p2 giveown` first'); return; }
      var cbQ = 0;
      if (p2Follow) cbQ = p2Follow.toUInt32() >>> 0;
      oL('p2 owned: the clone\'s own item duplicates');
      var fnQ = null;
      try {
        fnQ = new NativeFunction(ptr(0x77c124).add(124 * PS).readPointer(),
                                 'uint', ['pointer', 'pointer'], 'thiscall');
      } catch (eQ) { }
      for (var nq in p2Own) {
        var oq = p2Own[nq];
        if (!oq || !oq.geom) { oL('  ' + nq + ': no geom'); continue; }
        var gq = ptr(oq.geom);
        var clsQ = null;
        try { clsQ = worldRtti(tlU32(ptr(oq.obj), 0) >>> 0); } catch (eC) { }
        var drawQ = 0, dynQ = 0;
        try { drawQ = gq.add(0x58).readU16(); dynQ = gq.add(0x5a).readU16(); } catch (eD) { }
        var entQ = p2EntryByDrawId(oq.geom);
        oL('  ' + nq + '  obj 0x' + oq.obj.toString(16) + ' (' + (clsQ || '?') +
                 ')  geom 0x' + oq.geom.toString(16));
        oL('     drawId ' + drawQ + (drawQ ? '' : '  <<< NO DRAW ENTRY (never drawn)') +
                 '  dynParent ' + dynQ +
                 '  ctrl 0x' + (tlU32(gq, 0x3c) >>> 0).toString(16) +
                 '  parent 0x' + (tlU32(gq, 0x50) >>> 0).toString(16) +
                 '  geomPrim ' + (tlU32(gq, 0x68) >>> 0));
        if (entQ) {
          var eq = ptr(entQ);
          oL('     entry 0x' + entQ.toString(16) + '  prim ' +
                   (tlU32(eq, 0xa8) >>> 0) + '  bones ' + (tlU32(eq, 0xc4) >>> 0) +
                   '  at ' + eq.add(0x34).readFloat().toFixed(1) + ', ' +
                   eq.add(0x38).readFloat().toFixed(1) + ', ' +
                   eq.add(0x3c).readFloat().toFixed(1) +
                   '  attachedTo 0x' + (tlU32(eq, 0x98) >>> 0).toString(16));
        } else {
          oL('     no render entry');
        }
        var boneNow = -1;
        try { if (fnQ && cbQ) boneNow = fnQ(ptr(cbQ), gq) >>> 0; } catch (eB) { }
        oL('     attached at bone ' + oq.bone + ', slot124 on the clone says ' + boneNow);
        /* ORIGINAL vs DUPLICATE. The sword works and the hat does not, through the same code, so
           a field that differs only on the hat row is the cause. Item state is the suspect:
           ZItem's visible geom is chosen per state (m_rUseGeom on the active ZItemState). */
        var origQ = 0;
        for (var kq = 0; kq < p2MyAttaches.length; kq++) {
          if (p2MyAttaches[kq].name === nq && p2MyAttaches[kq].geom) {
            origQ = tlU32(ptr(p2MyAttaches[kq].geom), 0x60) >>> 0;
          }
        }
        if (!origQ) { oL('     (no original captured to compare against)'); continue; }
        var itemF = [[0x00c, 2, 'm_lGeomControl'], [0x00e, 1, 'm_Status'],
                     [0x048, 2, 'm_NrAttachGeom'], [0x050, 4, 'm_lCurrentState'],
                     [0x054, 4, 'm_rItemTemplate'], [0x0bc, 4, 'm_pItemTemplate'],
                     [0x064, 4, 'm_pStateRemove'], [0x068, 4, 'm_pStateReuse'],
                     [0x06c, 4, 'm_pDeactivateStates'], [0x070, 4, 'm_pActivateStates'],
                     [0x05c, 4, 'm_rItemOwner'], [0x060, 4, 'm_rMain']];
        function rdQ(base, off, sz) {
          try {
            if (sz === 1) return ptr(base).add(off).readU8();
            if (sz === 2) return ptr(base).add(off).readU16();
            return tlU32(ptr(base), off) >>> 0;
          } catch (e) { return -1; }
        }
        oL('     ORIGINAL 0x' + origQ.toString(16) + '  vs  OURS 0x' +
                 oq.obj.toString(16));
        for (var fq = 0; fq < itemF.length; fq++) {
          var a5 = rdQ(origQ, itemF[fq][0], itemF[fq][1]);
          var b5 = rdQ(oq.obj, itemF[fq][0], itemF[fq][1]);
          if (a5 === b5) continue;                       // only the differences matter here
          oL('       >> ' + itemF[fq][2] + ' +0x' + itemF[fq][0].toString(16) +
                   ': 0x' + a5.toString(16) + ' vs 0x' + b5.toString(16));
        }
        /* and the active state's geom, which is what actually decides whether anything draws */
        var stO = rdQ(origQ, 0x070, 4), stN = rdQ(oq.obj, 0x070, 4);
        if (stO || stN) {
          oL('       activateStates orig 0x' + (stO >>> 0).toString(16) +
                   '  ours 0x' + (stN >>> 0).toString(16));
          if (stO) {
            oL('         orig state: useGeom 0x' + (rdQ(stO, 0x4c, 4) >>> 0).toString(16) +
                     ' onlyVisible ' + rdQ(stO, 0x50, 1) +
                     ' reuseGeom ' + rdQ(stO, 0x44, 1) +
                     ' bits 0x' + (rdQ(stO, 0x30, 4) >>> 0).toString(16));
          }
          if (stN) {
            oL('         our  state: useGeom 0x' + (rdQ(stN, 0x4c, 4) >>> 0).toString(16) +
                     ' onlyVisible ' + rdQ(stN, 0x50, 1) +
                     ' reuseGeom ' + rdQ(stN, 0x44, 1) +
                     ' bits 0x' + (rdQ(stN, 0x30, 4) >>> 0).toString(16));
          }
        }
      }
      oL('(compare the hat with the sword: the sword is visible, so a field that differs');
      oL(' between them is why the hat is not.)');
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'errs')) {
      pushLine('p2 errs: ' + p2ErrN + ' placement error(s); step ' +
               (p2StepOff ? 'DISABLED' : 'on'));
      var any = false;
      for (var wk in p2ErrAt) { pushLine('   ' + wk + ': ' + p2ErrAt[wk]); any = true; }
      if (!any) pushLine('   none -- the follow tick has not thrown');
      if (p2Has(cmd, 'reset')) {
        p2ErrN = 0; p2ErrAt = {}; p2StepOff = false;
        pushLine('   counters cleared, step re-enabled');
      }
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'jitter')) {
      var jv2 = p2Nums(cmd);
      p2JitN = jv2.length ? (jv2[0] | 0) : 240;
      p2JitStride = jv2.length > 1 ? (jv2[1] | 0) : 1;
      if (p2JitStride < 1) p2JitStride = 1;
      p2JitFrame = 0;
      pushLine('p2 jitter: ' + p2JitN + ' samples, every ' + p2JitStride + ' frame(s) -- about ' +
               Math.round(p2JitN * p2JitStride * 6.5 / 1000) + 's of play');
      pushLine('  logs player-entry / navmesh / clone-geom / clone-entry + the attach pointers.');
      pushLine('  DO THE THING while it records (`p2 jitter 500 10` for a long window).');
      pushLine('  entrywrite is currently ' + (p2EntryWrite ? 'ON' : 'off'));
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'entrywrite')) {
      p2EntryWrite = !p2Has(cmd, 'off');
      pushLine('p2 entrywrite: ' + (p2EntryWrite ? 'ON' : 'off'));
      if (p2EntryWrite) {
        pushLine('  the clone\'s render entry (object-to-world, both copies) is written directly,');
        pushLine('  so the renderer uses our placement regardless of when the engine rebuilds it.');
      } else {
        pushLine('  back to geom-only placement; the engine rebuilds the entry on its own clock.');
      }
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'sheath')) {
      if (p2Has(cmd, 'off')) p2SheathOn = false;
      else if (p2Has(cmd, 'on')) p2SheathOn = true;
      var ownS = p2Own && p2Own['Sword_Hiro_01'];
      pushLine('p2 sheath: ' + (p2SheathOn ? 'ON' : 'off') + '   ' + p2SheathN + ' switch(es)');
      pushLine('  clone sword on bone ' + (ownS ? ownS.bone : 'n/a') +
               ', player sword geom 0x' + p2PlayerSword.toString(16));
      var kn = [];
      for (var bk in (p2ByBone['Sword_Hiro_01'] || {})) kn.push(bk);
      pushLine('  transforms known for bone(s): ' + (kn.length ? kn.join(', ') : 'none') +
               '   (31 = hand, 34 = sheathed)');
      if (!kn.length) {
        pushLine('  none captured -- reload the level so the engine\'s own attach calls are seen');
      }
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'animfields')) {
      /* slot 104 is confirmed fatal, so the clone's phase must be written into the
         ActiveAnimation object slot 101 returns. Find the field that carries it by measurement. */
      if (!p2AFN && !p2AFPlayer.length) {
        if (!p2ActObj) {
          pushLine('p2 animfields: no ActiveAnimation captured yet -- `p2 go`, then move about');
          pushLine('  for a second so a clip is mirrored, then run this again.');
          return;
        }
        var av2 = p2Nums(cmd);
        p2AFN = av2.length ? (av2[0] | 0) : 400;
        p2AFLo = {}; p2AFHi = {}; p2AFPlayer = [];
        pushLine('p2 animfields: sampling the clone\'s ActiveAnimation 0x' +
                 p2ActObj.toString(16) + ' for ' + p2AFN + ' frames.');
        pushLine('  WALK AND RUN a little (so a clip cycles), then run `p2 animfields` again.');
        return;
      }
      if (p2AFN > 0) { pushLine('p2 animfields: still sampling (' + p2AFN + ' left)'); return; }
      var pl = p2AFPlayer;
      var plo = Math.min.apply(null, pl), phi = Math.max.apply(null, pl);
      pushLine('p2 animfields: ' + pl.length + ' samples; the player\'s frame ran ' +
               plo.toFixed(2) + '..' + phi.toFixed(2));
      log('p2 animfields: player frame ' + plo.toFixed(3) + '..' + phi.toFixed(3));
      var hits = 0;
      for (var k in p2AFLo) {
        var lo = p2AFLo[k], hi = p2AFHi[k], span = hi - lo;
        if (span < 0.01) continue;
        var tag = '';
        if (lo >= -0.05 && hi <= 1.05 && span > 0.3) tag = '   <<< 0..1, looks like the phase';
        else if (span > 0.3 && hi < 1e4) tag = '   (moves)';
        var line = '  +0x' + (k | 0).toString(16) + '  ' + lo.toFixed(3) + ' .. ' + hi.toFixed(3) +
                   '  span ' + span.toFixed(3) + tag;
        pushLine(line);
        log('p2 animfields:' + line);
        if (++hits > 18) break;
      }
      if (!hits) {
        pushLine('  nothing in the first 0x' + p2AFSpan.toString(16) + ' bytes moved --');
        pushLine('  try `p2 animfields 400` again after a wider window, or the phase lives');
        pushLine('  elsewhere (the clip header, or a per-bone blend).');
      }
      p2AFPlayer = [];
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'sync')) {
      p2SyncOn = !p2Has(cmd, 'off');
      pushLine('p2 sync: ' + (p2SyncOn ? 'ON' : 'off') + '   (' + p2SyncN + ' frame(s) pushed, ' +
               p2SyncErr + ' error(s))');
      if (p2SyncOn) {
        pushLine('  the clone\'s clip frame now follows yours (slot 104), so one-shot animations');
        pushLine('  line up -- the hat should travel from hand to head instead of appearing on it.');
        pushLine('  ⚠ slot 104 is on the list of calls reported to crash a hand-built body. It is');
        pushLine('  only called for a clip the clone already holds. `p2 sync off` if anything goes');
        pushLine('  wrong.');
      }
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'seg')) {
      if (p2Has(cmd, 'off')) p2SegMode = 'off';
      else if (p2Has(cmd, 'seg')) p2SegMode = 'seg';
      else if (p2Has(cmd, 'act')) p2SegMode = 'act';
      pushLine('p2 seg: ' + p2SegMode + '   (' + p2SegN + ' attack segment(s) mirrored so far)');
      if (p2SegMode === 'act') {
        pushLine('  attacks mirrored via ActivateAnim(segment header, 3) -- the path already');
        pushLine('  proven safe on our body.');
      } else if (p2SegMode === 'seg') {
        pushLine('  slot 100 replayed VERBATIM with the engine\'s own args -- exact, but the');
        pushLine('  standing note is that slot 100 crashes our body. `p2 seg act` if it does.');
      } else {
        pushLine('  attack mirroring off; the clone will hold its last pose when you swing.');
      }
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'facesrc')) {
      p2FaceSrc = p2Has(cmd, 'delta') ? 'delta' : 'entry';
      pushLine('p2 facesrc: ' + p2FaceSrc + (p2FaceSrc === 'entry'
        ? '  -- the render entry\'s own 3x3, the player\'s real rendered orientation'
        : '  -- derived from the movement delta (the old path)'));
      pushLine('  entry matrix used ' + p2FaceEntryOk + ' time(s), unavailable ' +
               p2FaceEntryMiss);
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'entryxz')) {
      p2EntryXZ = !p2Has(cmd, 'off');
      pushLine('p2 entryxz: ' + (p2EntryXZ ? 'ON -- X/Z from the render entry (root motion, ' +
               'so the sword lunge carries)' : 'OFF -- X/Z from the navmesh node; the entry ' +
               'still supplies Y, so the jump and Q keep working'));
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'face')) {
      var fv = p2Nums(cmd);
      if (!fv.length) {
        pushLine('p2 face: min ' + p2FaceMin + '  trust ' + p2FaceTrust +
                 '  (reversals rejected so far: ' + p2FaceRej + ')');
        pushLine('  below min the delta is noise; a near-reversal needs a step over trust');
        pushLine('  `p2 face 2 8` is the default; `p2 face 0.5 0.5` is the old flippy behaviour');
        return;
      }
      p2FaceMin = fv[0];
      if (fv.length > 1) p2FaceTrust = fv[1];
      p2FaceRej = 0;
      pushLine('p2 face: min ' + p2FaceMin + ', trust ' + p2FaceTrust);
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'animtrace')) {
      var tv = p2Nums(cmd);
      p2TraceN = tv.length ? (tv[0] | 0) : 400;
      pushLine('p2 animtrace: logging the next ' + p2TraceN +
               ' SetBoneFrameBlend calls on the player');
      pushLine('  ATTACK NOW (a few swings from standstill), then say done -- it goes to the');
      pushLine('  launcher log, so I read it directly rather than you copying it out.');
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'giveown')) {
      /* THE CLONE'S OWN ITEMS. `p2 give` proved the attach works but MOVES the player's geoms
         (one geom, one transform). So have the engine duplicate each item's owner object --
         slot 79 ZGROUP::DuplicateInit(group, pos, dir, name, bool), the call behind `p2 clone`
         and this project's only visible runtime duplicate; it is slot 79 on ZFFItemWeapon,
         ZFFItem and ZGROUP alike, all inheriting ZGROUP's -- then attach the duplicate's own
         m_pBaseGeom with the bone and offset the engine itself used. */
      var cbO = 0;
      if (p2Follow) cbO = p2Follow.toUInt32() >>> 0;
      else if (p2Last && p2Last.mB) {
        cbO = (typeof p2Last.mB === 'object' && p2Last.mB.toUInt32)
          ? (p2Last.mB.toUInt32() >>> 0) : (p2Last.mB >>> 0);
      }
      if (!cbO) { pushLine('p2 giveown: no clone -- `p2 go` first'); return; }
      if (!p2MyAttaches.length) {
        pushLine('p2 giveown: no captured items -- reload the level with this build running');
        return;
      }
      var gqO = tlU32(0x863810, 0), pqO = gqO ? tlU32(gqO, 0xa8) : 0;
      var roomO = pqO ? tlU32(pqO, 0x98) : 0;
      if (!roomO) { pushLine('p2 giveown: no main room'); return; }
      var facO = tlU32(0x883ff8, 0) >>> 0;
      if (!facO) { pushLine('p2 giveown: no factory global'); return; }
      var lockAtO = ptr(facO).add(0x28);
      var lock0O = lockAtO.readU8(), gate0O = ptr(0x883ffc).readU8();
      if (lock0O || gate0O) {
        /* both assert when non-zero; cleared across the call and put back, as `p2 clone` does */
        try { lockAtO.writeU8(0); ptr(0x883ffc).writeU8(0); } catch (e) { }
      }
      if (!p2GiveMat) {
        p2GiveMat = Memory.alloc(36); p2GivePos = Memory.alloc(12);
        p2Keep.push(p2GiveMat, p2GivePos);
      }
      var hereO = worldPlayerPos() || [0, 0, 0];
      var posO = Memory.alloc(12), dirO = Memory.alloc(12);
      p2Keep.push(posO, dirO);
      posO.writeFloat(hereO[0] + 150); posO.add(4).writeFloat(hereO[1]);
      posO.add(8).writeFloat(hereO[2]);
      dirO.writeFloat(0); dirO.add(4).writeFloat(0); dirO.add(8).writeFloat(1);
      /* THIS BODY'S OWN ITEMS. Captures are tagged with the player's model, so a body is given
         what belongs to ITS model, with the untagged ones as a fallback; `p2 giveown all` ignores
         the filter. Without this Futo's hammer and Kunoichi's spear went to every clone. */
      var myPrimO = 0;
      try {
        var mgO = tlU32(ptr(cbO), 4) >>> 0;
        myPrimO = mgO ? (tlU32(ptr(mgO), 0x68) >>> 0) : 0;
      } catch (eP0) { }
      var allO = p2Has(cmd, 'all');
      var byNameO = {}, minePickO = {}, anyPickO = {};
      /* ⚠ keep every BONE variant, not just the last record per name: the sword is attached
         twice (bone 31 in hand, bone 34 sheathed) and "last wins" discarded the in-hand
         transform, which is exactly what the sheathe/draw mirroring needs. The LAST record is
         still what the item is given on creation (the state the game settled on). */
      for (var io2 = 0; io2 < p2MyAttaches.length; io2++) {
        var ro2 = p2MyAttaches[io2];
        if (!ro2.geom) continue;
        p2ByBone[ro2.name] = p2ByBone[ro2.name] || {};
        p2ByBone[ro2.name][ro2.bone >>> 0] = ro2;
        if (ro2.name === 'Sword_Hiro_01') p2PlayerSword = ro2.geom;
        /* ⚠ WHICH RECORD, when an item was attached more than once? Taking the LAST attach let
           the engine's own timing decide: the sheath is attached at bone 34 on the back at rest
           and bone 31 in the hand while the sword is drawn, so whichever came last before the
           build decided where the holster went -- the hand in one copy, the back in the other,
           with identical code.
           A sheath prefers the BACK; everything else keeps its FIRST (level-load) attach; the
           sword is left to the sheath sync, which moves it to match the peer. */
        var isSheath = ro2.name.indexOf('Sheath') >= 0;
        var isSword = ro2.name.indexOf('Sword_') === 0;
        var takeIt = function (have) {
          if (have === undefined) return true;                 // first one wins by default
          if (isSheath) return (ro2.bone >>> 0) === 34 && (have.bone >>> 0) !== 34;
          if (isSword) return true;                            // the sheath sync owns the sword
          return false;
        };
        if (myPrimO && (ro2.owner >>> 0) === (myPrimO >>> 0)) {
          if (takeIt(minePickO[ro2.name])) minePickO[ro2.name] = ro2;
        }
        if (takeIt(anyPickO[ro2.name])) anyPickO[ro2.name] = ro2;
      }
      var pickedWhatO;
      if (allO) { byNameO = anyPickO; pickedWhatO = 'every captured item'; }
      else {
        var nMineO = 0;
        for (var mk in minePickO) { byNameO[mk] = minePickO[mk]; nMineO++; }
        if (nMineO) pickedWhatO = nMineO + ' item(s) belonging to model ' + myPrimO;
        else { byNameO = anyPickO; pickedWhatO = 'nothing tagged for model ' + myPrimO +
                                                 ' -- falling back to every captured item'; }
      }
      try {
        pushLine('p2 giveown: ' + pickedWhatO);
        log('p2 giveown: model ' + myPrimO + ' -> ' + pickedWhatO);
      } catch (eL9) { }
      /* bare `p2 giveown` = EVERY captured item, the hat included once it has been worn
         (it attaches on USE, bone 32, so it is not in the set at level load). `p2 giveown sword`
         narrows it. The old default silently excluded everything but the sword and holster, with
         `cloth` as an undocumented "all" switch. */
      var wantO = p2Has(cmd, 'sword') ? ['Sword_Hiro_01', 'SwordSheath_Hiro_01'] : null;
      var attFn = null;
      try {
        attFn = new NativeFunction(ptr(tlU32(ptr(cbO), 0) >>> 0).add(122 * PS).readPointer(),
                                   'bool', ['pointer', 'pointer', 'uint', 'pointer', 'pointer'],
                                   'thiscall');
      } catch (eB) { pushLine('p2 giveown: cannot bind the attach slot: ' + eB); }
      p2Own = p2Own || {};
      p2Own = p2Own || {};
      for (var nmO in byNameO) {
        if (wantO && wantO.indexOf(nmO) < 0) continue;
        /* IDEMPOTENT. A second run duplicated everything again: the clone accumulated items, the
           12-slot attach table filled, attaches began returning false, and calling on into that
           crashed the game. Own it already -> leave it alone. */
        if (p2Own[nmO] && p2Own[nmO].geom) {
          pushLine('  "' + nmO + '" already owned (geom 0x' + p2Own[nmO].geom.toString(16) +
                   ', bone ' + p2Own[nmO].bone + ') -- skipped');
          continue;
        }
        var rO = byNameO[nmO];
        var ownO = tlU32(ptr(rO.geom), 0x60) >>> 0;
        if (!ownO) { pushLine('  "' + nmO + '": geom has no owner to duplicate'); continue; }
        try {
          var nmBuf = Memory.allocUtf8String('P2' + nmO);
          p2Keep.push(nmBuf);
          /* TRY THE VARIANTS. Slot 79 with the main room works for ZFFItemWeapon/ZFFItem and
             dereferences null for cloth, whose owner(+0x60) reports RTTI ZGROUP -- i.e. the
             parent group, not the owning ZCloth -- and whose group differs from the swords'.
             The call is proven, so this is an argument problem: try the cheap candidates and
             log which one takes. */
          var ownParent = tlU32(ptr(rO.geom), 0x50) >>> 0;
          /* ⚠ THE ORDER MATTERS, INCLUDING THE ATTEMPTS THAT FAULT.
             When the cloth first became visible, the sequence was: slot 79 + main room (access
             violation), slot 79 + the geom's own m_pParent (access violation), then slot 78 +
             main room, which returned an object -- and the snor and head tie appeared.
             I then "tidied" this to pick slot 78 directly for ZGROUP, since the faults looked
             like noise to skip. The cloth then duplicated, attached, returned true and DID NOT
             RENDER. So the faulting slot-79 attempts are doing something the slot-78 duplicate
             needs -- partial initialisation before they die -- and skipping them is not free.
             Order restored exactly. Do not "optimise" this again without testing the cloth in
             game; an attach that returns true is not evidence that the item is visible. */
          var ownParent = tlU32(ptr(rO.geom), 0x50) >>> 0;
          var ownCls = null;
          try { ownCls = worldRtti(tlU32(ptr(ownO), 0) >>> 0); } catch (eR2) { }
          log('p2 giveown: "' + nmO + '" owner class ' + (ownCls || '?'));
          /* ⚠ NO DELIBERATE FAULTS. The old order tried slot 79 first for everything, which on
             a ZGROUP (the cloth) raised TWO access violations before slot 78 succeeded. I kept
             them because the cloth only became visible after that sweep -- but the log finally
             caught what they cost: an engine assert at pc=0x435131 right after giveown, killing
             the game. That is almost certainly the intermittent `p2 go` crash all along, which I
             had blamed on re-entrancy and on my own item writes in turn.
             With the VARIANT now understood, "the faults made it visible" looks like a
             coincidence of timing rather than cause: visibility follows the variant. So go
             straight to the call that works for each class and raise no faults at all. */
          var ownCls = null;
          try { ownCls = worldRtti(tlU32(ptr(ownO), 0) >>> 0); } catch (eR3) { }
          /* ⚠ AN OWNER WE CANNOT NAME IS NEVER DUPLICATED. Measured 2026-10-28, the crash that
             took copy 1 down 1.5s after `p2 go`: Cloth#02, Cloth and SwordSheath_Hiro_01 all came
             back "owner class ?", so clothLike was false, so slot 79 ran and faulted (access
             violation at 0x13c), then slot 78 ran and faulted (0x138) -- six faults inside engine
             duplicate routines, each one abandoned halfway. The next pool sweep then freed an
             object whose refcount was already negative and the game died on the double-free
             assert at 0x437e56 (log: "p2Where=idle clone=... arm=pending").
             Those faults buy nothing: not one unidentified owner has ever returned a duplicate.
             So skip the item and make no engine call at all. The clone loses that item, which is
             exactly where it already was -- it lost it anyway, and took the game with it. */
          if (!ownCls) {
            pushLine('  "' + nmO + '": owner class unreadable (vt 0x' +
                     (tlU32(ptr(ownO), 0) >>> 0).toString(16) + ') -- skipped, not duplicated');
            log('p2 giveown: "' + nmO + '" owner class UNREADABLE (vt 0x' +
                (tlU32(ptr(ownO), 0) >>> 0).toString(16) + ') -- skipped, no duplicate call.' +
                ' Both variants fault on this and the faults are what kill the game at 0x437e56.');
            continue;
          }
          var clothLike = (ownCls === 'ZGROUP' || ownCls === 'ZCloth');
          log('p2 giveown: "' + nmO + '" owner class ' + (ownCls || '?') +
              (clothLike ? ' -> slot 78 (no faults)' : ' -> slot 79'));
          var tries = clothLike
            ? [{ what: 'slot78 + main room', slot: 78, self: ownO, group: roomO }]
            : [{ what: 'slot79 + main room', slot: 79, self: ownO, group: roomO },
               { what: 'slot78 + main room', slot: 78, self: ownO, group: roomO }];
          /* `p2 hatdup <slot>` forces the hat down one path only, so the two can be compared.
             The cloth is visible only via slot 78 and the hat has only ever used 79. */
          if (nmO === 'Hat_Hiro_01' && p2HatSlot) {
            tries = [{ what: 'slot' + p2HatSlot + ' + main room (forced)',
                       slot: p2HatSlot, self: ownO, group: roomO }];
          }
          var outO = null;
          for (var ti = 0; ti < tries.length && (!outO || outO.isNull()); ti++) {
            var tr = tries[ti];
            if (!tr.self || !tr.group) continue;
            try {
              var fnD = new NativeFunction(
                ptr(tlU32(ptr(tr.self), 0) >>> 0).add(tr.slot * PS).readPointer(), 'pointer',
                ['pointer', 'pointer', 'pointer', 'pointer', 'pointer', 'int'], 'thiscall');
              outO = fnD(ptr(tr.self), ptr(tr.group), posO, dirO, nmBuf, 1);
              log('p2 giveown: "' + nmO + '" ' + tr.what + ' -> ' +
                  (outO && !outO.isNull() ? outO : 'null'));
            } catch (eT) {
              outO = null;
              log('p2 giveown: "' + nmO + '" ' + tr.what + ' threw ' + eT +
                  ' -- no further variants for this item');
              /* ⚠ STOP. The engine routine died partway through, so the object it was building is
                 half-initialised; calling the next variant on it is the other route to a negative
                 refcount and the 0x437e56 double free. One fault is a failed item, two is a dead
                 game. */
              break;
            }
          }
          if (!outO || outO.isNull()) {
            pushLine('  "' + nmO + '": every duplication variant failed (see the log)');
            log('p2 giveown: "' + nmO + '" ALL VARIANTS FAILED');
            continue;
          }
          var ngO = tlU32(outO, 4) >>> 0;
          pushLine('  "' + nmO + '" dup ' + outO + '  geom 0x' + ngO.toString(16) +
                   '  vt 0x' + (tlU32(outO, 0) >>> 0).toString(16));
          log('p2 giveown: "' + nmO + '" dup ' + outO + ' geom 0x' + ngO.toString(16) +
              ' bone ' + rO.bone);
          if (!ngO) { pushLine('     the duplicate has no base geom'); continue; }
          /* ⚠ THE SAME TWO TREATMENTS THE BODY GETS. The engine asserts at 0x45b1fe that an
             object reachable from a draw entry has m_Status (+0x0e) == 5 and passes the validator
             at 0x4fb1b0, which refuses control bit 0x400. The clone's own build does both ("tag
             +0x0e=5 (must be 5) validator=ok"); a duplicate from slot 78/79 gets neither, and the
             first entry walk that reaches one kills the game -- which is the crash when the second
             player connects. */
          try {
            var stO = ptr(outO).add(0x0e).readU8();
            if (stO !== 5) {
              ptr(outO).add(0x0e).writeU8(5);
              log('p2 giveown: "' + nmO + '" m_Status ' + stO + ' -> 5 (the engine demands 5 for' +
                  ' anything a draw entry reaches)');
            }
            var cwO = tlU32(ptr(ngO), 0x3c) >>> 0;
            if (cwO & 0x400) {
              ptr(ngO).add(0x3c).writeU32((cwO & ~0x400) >>> 0);
              log('p2 giveown: "' + nmO + '" cleared control bit 0x400 (0x' +
                  cwO.toString(16) + ' -> 0x' + ((cwO & ~0x400) >>> 0).toString(16) +
                  ') -- the validator refuses it');
            }
          } catch (eTag) {
            log('p2 giveown: "' + nmO + '" could not be tagged: ' + eTag);
          }
          if (attFn) {
            for (var mO = 0; mO < 9; mO++) {
              p2GiveMat.add(mO * 4).writeFloat(rO.mat.length === 9 ? rO.mat[mO]
                                               : (mO % 4 === 0 ? 1.0 : 0.0));
            }
            for (var vO = 0; vO < 3; vO++) p2GivePos.add(vO * 4).writeFloat(rO.pos[vO]);
            var okO = attFn(ptr(cbO), ptr(ngO), rO.bone >>> 0, p2GiveMat, p2GivePos);
            pushLine('     attached to bone ' + rO.bone + ' -> ' + okO);
            log('p2 giveown:   attach "' + nmO + '" bone ' + rO.bone + ' -> ' + okO);
            if (!okO) {
              /* a failed attach is never followed by anything else -- doing that is what crashed
                 the game on the second `p2 giveown` */
              pushLine('     attach FAILED -- leaving this duplicate alone');
              continue;
            }
            /* ⚠ WRITES INTO ENGINE STATE DO NOT BELONG HERE. Chasing the invisible hat I
               tried, in order: copying the original's control flags (a no-op, and it proved the
               player's own visible hat also lacks 0x200000), ZGEOM::Activate (slot 21) on the
               fresh duplicate, and clearing control bit 0x400 by hand. None made the hat appear
               and together they crashed the game twice -- once on `p2 giveown` and once on
               `p2 go`, which takes the whole second player down with it.
               The control word is engine bookkeeping (room lists, draw state), not a set of
               independent switches to flip from outside. `p2 hatwatch` watches what the engine
               itself changes when the player equips the hat; that is what to replicate. */
            p2Own[nmO] = { obj: outO.toUInt32() >>> 0, geom: ngO, bone: rO.bone >>> 0 };
          }
        } catch (eD) {
          pushLine('  "' + nmO + '": ' + eD);
          log('p2 giveown: "' + nmO + '" FAILED: ' + eD);
        }
      }
      try { lockAtO.writeU8(lock0O); ptr(0x883ffc).writeU8(gate0O); } catch (e) { }
      var bmO = tlU32(ptr(cbO), 0x9c) >>> 0;
      pushLine('p2 giveown: clone attach count now ' +
               (bmO ? (tlU32(ptr(bmO), 0x14) >>> 0) : '?') +
               '  (your own sword should still be yours)');
      pushLine('  bare = every captured item; `p2 giveown sword` for just the sword set.');
      pushLine('  the HAT attaches on USE, so wear it once and run this again.');
      return;
    }
    if (name === 'p2' && (p2Sub(cmd, 'give') || p2Sub(cmd, 'take'))) {
      var giving = p2Sub(cmd, 'give');
      var cbG = 0;
      if (p2Follow) cbG = p2Follow.toUInt32() >>> 0;
      else if (p2Last && p2Last.mB) {
        cbG = (typeof p2Last.mB === 'object' && p2Last.mB.toUInt32)
          ? (p2Last.mB.toUInt32() >>> 0) : (p2Last.mB >>> 0);
      }
      if (!cbG) { pushLine('p2 ' + (giving ? 'give' : 'take') + ': no clone -- `p2 go` first'); return; }
      if (!p2MyAttaches.length) {
        pushLine('p2 give: no captured items -- reload the level with this build running');
        return;
      }
      /* the LAST record per item name: the sword is attached twice (bone 31 in hand, then bone 34
         sheathed) and the later one is the state the game settled on */
      var byName = {};
      for (var ig = 0; ig < p2MyAttaches.length; ig++) {
        var rg = p2MyAttaches[ig];
        if (rg.geom) byName[rg.name] = rg;
      }
      if (!p2GiveMat) {
        p2GiveMat = Memory.alloc(36); p2GivePos = Memory.alloc(12);
        p2Keep.push(p2GiveMat, p2GivePos);
      }
      var vtG = tlU32(ptr(cbG), 0) >>> 0;
      if (!vtG) { pushLine('p2 give: the clone has no vtable?'); return; }
      var fnG;
      try {
        fnG = new NativeFunction(ptr(vtG).add((giving ? 122 : 123) * PS).readPointer(),
                                 giving ? 'bool' : 'void',
                                 giving ? ['pointer', 'pointer', 'uint', 'pointer', 'pointer']
                                        : ['pointer', 'pointer', 'uint'], 'thiscall');
      } catch (eG) { pushLine('p2 give: cannot bind slot: ' + eG); return; }
      var want = p2Has(cmd, 'sword') ? ['Sword_Hiro_01', 'SwordSheath_Hiro_01'] : null;
      var did = 0;
      for (var nm in byName) {
        if (want && want.indexOf(nm) < 0) continue;
        var r = byName[nm];
        try {
          if (giving) {
            for (var m = 0; m < 9; m++) {
              p2GiveMat.add(m * 4).writeFloat(r.mat.length === 9 ? r.mat[m]
                                              : (m % 4 === 0 ? 1.0 : 0.0));
            }
            for (var v = 0; v < 3; v++) p2GivePos.add(v * 4).writeFloat(r.pos[v]);
            var ok = fnG(ptr(cbG), ptr(r.geom), r.bone >>> 0, p2GiveMat, p2GivePos);
            pushLine('  attach "' + nm + '" geom 0x' + r.geom.toString(16) + ' -> bone ' +
                     r.bone + '  returned ' + ok);
          } else {
            fnG(ptr(cbG), ptr(r.geom), r.bone >>> 0);
            pushLine('  detach "' + nm + '" from bone ' + r.bone);
          }
          did++;
        } catch (eA) { pushLine('  "' + nm + '" threw ' + eA); }
      }
      var bmG = tlU32(ptr(cbG), 0x9c) >>> 0;
      pushLine('p2 ' + (giving ? 'give' : 'take') + ': ' + did + ' item(s); clone attach count now ' +
               (bmG ? (tlU32(ptr(bmG), 0x14) >>> 0) : '?'));
      if (giving) {
        pushLine('  EXPECT the sword to MOVE off the player: one geom has one transform.');
        pushLine('  `p2 take` puts it back. `p2 give sword` for just the sword and sheath.');
      }
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'entrycmp')) {
      /* WHY the clone is missing the sword and the hat, as a named field rather than a guess.
         The items are not separate drawables (no render entry, geom prim 0, owner m_Model 0), so
         they are parts of Hiro's skinned model -- and the clone uses the same prim 4779 yet does
         not show them. These are the fields that can suppress parts of a model. */
      var pbC = p2PlayerBody() >>> 0;
      var pgC = pbC ? (tlU32(ptr(pbC), 4) >>> 0) : 0;
      /* p2Last keeps the body as mB (there is no .body field) and it may be a number or a
         NativePointer depending on which build path created it */
      var cbC = 0;
      if (p2Follow) cbC = p2Follow.toUInt32() >>> 0;
      else if (p2Last && p2Last.mB) {
        cbC = (typeof p2Last.mB === 'object' && p2Last.mB.toUInt32)
          ? (p2Last.mB.toUInt32() >>> 0) : (p2Last.mB >>> 0);
      }
      var cgC = cbC ? (tlU32(ptr(cbC), 4) >>> 0) : 0;
      if (!pgC) { pushLine('p2 entrycmp: no player'); return; }
      if (!cgC) { pushLine('p2 entrycmp: no clone -- run `p2 go` first'); return; }
      var pe = p2EntryByDrawId(pgC), ce = p2EntryByDrawId(cgC);
      pushLine('p2 entrycmp: player geom 0x' + pgC.toString(16) + ' drawId ' +
               ptr(pgC).add(0x58).readU16() + ' entry 0x' + pe.toString(16));
      pushLine('             clone  geom 0x' + cgC.toString(16) + ' drawId ' +
               ptr(cgC).add(0x58).readU16() + ' entry 0x' + ce.toString(16));
      if (!pe || !ce) { pushLine('  one of them has no entry -- nothing to compare'); return; }
      var ef = [[0x04, 1, 'm_lLODLevelsActive'], [0x05, 1, 'm_lLODLevelsWanted'],
                [0x06, 1, 'm_lVariantId'], [0x07, 1, 'm_lGeomListsControl'],
                [0x08, 1, 'm_lChildView'], [0x09, 1, 'm_lDrawDestinationOverride'],
                [0x0a, 1, 'm_lEntryListsMask'], [0x0b, 1, 'm_lExtraFlags'],
                [0x0c, 2, 'm_lControl'], [0x0e, 2, 'm_lNumRenderEntryInstances'],
                [0x70, 4, 'm_lHiddenBoneIndices'], [0x74, 4, 'm_pPlanes'],
                [0x88, 4, 'm_pRenderEntryInstances'], [0x8c, 4, 'm_pEnvironment'],
                [0x98, 4, 'm_pAttachedTo'], [0x9c, 4, 'm_AlwaysInShadowColor'],
                [0xa0, 4, 'm_pLODTable'], [0xa8, 4, 'm_lPrim'],
                [0xac, 4, 'm_lLODLevelsOverride'], [0xb8, 4, 'm_pBoneData'],
                [0xbc, 4, 'm_pLightData'], [0xc4, 4, 'm_lNumAllocatedBones'],
                [0xc8, 1, 'm_LodLevelsAvailable']];
      function rd(base, off, sz) {
        try {
          if (sz === 1) return ptr(base).add(off).readU8();
          if (sz === 2) return ptr(base).add(off).readU16();
          return tlU32(ptr(base), off) >>> 0;
        } catch (e) { return -1; }
      }
      pushLine('  ZRenderEntry           player      clone');
      for (var fi = 0; fi < ef.length; fi++) {
        var a1 = rd(pe, ef[fi][0], ef[fi][1]), b1 = rd(ce, ef[fi][0], ef[fi][1]);
        var same = (a1 === b1);
        pushLine('  ' + (same ? '   ' : '>> ') + ef[fi][2] +
                 '  +0x' + ef[fi][0].toString(16) + ' = 0x' + a1.toString(16) +
                 '   vs 0x' + b1.toString(16) + (same ? '' : '   <-- DIFFERS'));
      }
      /* and the object-side fields that hide parts */
      var of = [[0x4c, 4, 'ZLNKOBJ m_lVariantId'], [0x84, 4, 'ZLNKOBJ m_Model'],
                [0x68, 4, 'ZLNKOBJ m_TrailObj'], [0x18, 4, 'm_pMotions2BoneCount']];
      pushLine('  object');
      for (var oi = 0; oi < of.length; oi++) {
        var a2 = rd(pbC, of[oi][0], of[oi][1]), b2 = rd(cbC, of[oi][0], of[oi][1]);
        pushLine('  ' + (a2 === b2 ? '   ' : '>> ') + of[oi][2] + ' = 0x' + a2.toString(16) +
                 '   vs 0x' + b2.toString(16) + (a2 === b2 ? '' : '   <-- DIFFERS'));
      }
      var pbm = tlU32(ptr(pbC), 0x9c) >>> 0, cbm = cbC ? (tlU32(ptr(cbC), 0x9c) >>> 0) : 0;
      pushLine('  ZBoneModifyBase  player 0x' + pbm.toString(16) + '  clone 0x' + cbm.toString(16));
      if (pbm && cbm) {
        var bf = [[0x00, 1, 'm_bIsPlayer'], [0x04, 4, 'm_lHiddenBoneIds'],
                  [0x10, 2, 'm_lNumActiveBones'], [0x13, 1, 'm_bPassive'],
                  [0x14, 4, 'attached count'], [0x2f4, 4, 'm_fGlobalScale(bits)'],
                  [0x314, 4, 'm_SwapHands']];
        for (var bi = 0; bi < bf.length; bi++) {
          var a3 = rd(pbm, bf[bi][0], bf[bi][1]), b3 = rd(cbm, bf[bi][0], bf[bi][1]);
          pushLine('  ' + (a3 === b3 ? '   ' : '>> ') + bf[bi][2] +
                   '  +0x' + bf[bi][0].toString(16) + ' = 0x' + a3.toString(16) +
                   '   vs 0x' + b3.toString(16) + (a3 === b3 ? '' : '   <-- DIFFERS'));
        }
      }
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'itemprim')) {
      if (!p2MyAttaches.length) {
        pushLine('p2 itemprim: nothing captured -- reload the level with this build running');
        return;
      }
      pushLine('p2 itemprim: entry lookup via the renderer id table (instant)');
      var pbI = p2PlayerBody() >>> 0;
      /* the player's own body first, as the control: we know its entry carries prim 4779 */
      var rows = [];
      try {
        var pgI = tlU32(ptr(pbI), 4) >>> 0;
        if (pgI) rows.push({ label: 'PLAYER BODY (control)', geom: pgI, bone: -1 });
      } catch (e) { }
      var seenG = {};
      for (var ip = 0; ip < p2MyAttaches.length; ip++) {
        var rp = p2MyAttaches[ip];
        if (!rp.geom || seenG[rp.geom]) continue;
        seenG[rp.geom] = 1;
        rows.push({ label: rp.name, geom: rp.geom, bone: rp.bone });
      }
      for (var ir = 0; ir < rows.length; ir++) {
        var row = rows[ir];
        var ent = p2EntryByDrawId(row.geom);  // id table only -- never the 22s scan
        if (!ent) {
          pushLine('  ' + row.label + ': geom 0x' + row.geom.toString(16) +
                   '  drawId ' + ptr(row.geom).add(0x58).readU16() + ' -- NO render entry');
          continue;
        }
        var ep = ptr(ent);
        var eprim = tlU32(ep, 0xa8) >>> 0;
        var ebones = tlU32(ep, 0xc4) >>> 0;
        var ebd = tlU32(ep, 0xb8) >>> 0;
        pushLine('  ' + row.label + (row.bone >= 0 ? '  bone ' + row.bone : ''));
        pushLine('     geom 0x' + row.geom.toString(16) + '  geomPrim ' +
                 (tlU32(ptr(row.geom), 0x68) >>> 0) + '   ENTRY 0x' + ent.toString(16) +
                 '  vt 0x' + (tlU32(ep, 0) >>> 0).toString(16));
        pushLine('     entry m_lPrim ' + eprim + '   bones ' + ebones +
                 '   boneData 0x' + ebd.toString(16) +
                 '   worldPos ' + ep.add(0x34).readFloat().toFixed(1) + ', ' +
                 ep.add(0x38).readFloat().toFixed(1) + ', ' +
                 ep.add(0x3c).readFloat().toFixed(1));
      }
      pushLine('A non-zero entry m_lPrim on the sword = the prim the clone\'s sword geom needs.');
      pushLine('All zero = the sword is part of Hiro\'s skinned model, so the clone needs its');
      pushLine('model\'s other PARTS drawn instead of an attached item.');
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'itemobj')) {
      /* Every item geom has m_lPrim == 0, so the mesh comes from the OWNER (geom+0x60), not from
         the geom's prim -- which is why the clone's items cannot be built the way `p2 build`
         builds its body. Dissect the owner so we know what to construct. */
      if (!p2MyAttaches.length) {
        pushLine('p2 itemobj: nothing captured -- reload the level with this build running');
        return;
      }
      var seenOwn = {};
      for (var ii = 0; ii < p2MyAttaches.length; ii++) {
        var ri = p2MyAttaches[ii];
        if (!ri.geom) continue;
        var gi = ptr(ri.geom);
        var own = tlU32(gi, 0x60) >>> 0;
        var key = ri.name + '/' + own;
        if (seenOwn[key]) continue;
        seenOwn[key] = 1;
        pushLine('--- "' + ri.name + '"  geom 0x' + ri.geom.toString(16) +
                 '  bone ' + ri.bone + '  prim ' + ri.prim);
        if (!own) { pushLine('    owner(+0x60) is NULL -- the geom stands alone'); continue; }
        var vto = tlU32(ptr(own), 0) >>> 0;
        var cls = null;
        try { cls = worldRtti(vto); } catch (eR) { }
        pushLine('    owner 0x' + own.toString(16) + '  vtable 0x' + vto.toString(16) +
                 '  = ' + (cls || 'unknown (no RTTI)'));
        /* if it is ZLNKOBJ-shaped these are m_pBaseGeom / m_Model / m_pBoneModify */
        var w4 = tlU32(ptr(own), 4) >>> 0;
        pushLine('    +0x04 0x' + w4.toString(16) +
                 (w4 === ri.geom ? '  == this geom (m_pBaseGeom)' : '  (not this geom)') +
                 '   +0x84 0x' + (tlU32(ptr(own), 0x84) >>> 0).toString(16) +
                 '   +0x9c 0x' + (tlU32(ptr(own), 0x9c) >>> 0).toString(16));
        var row = '';
        for (var wi = 0; wi < 16; wi++) {
          row += ('00000000' + (tlU32(ptr(own), wi * 4) >>> 0).toString(16)).slice(-8) + ' ';
          if (wi === 7) { pushLine('    w0-7   ' + row); row = ''; }
        }
        pushLine('    w8-15  ' + row);
      }
      pushLine('(`p2 attachlog` for the raw calls, `p2 attachlog all` for NPC items)');
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'attachlog')) {
      pushLine('p2 attachlog: ' + p2AttachN + ' call(s) seen; player ' +
               p2MyAttaches.length + ', others ' + p2Attaches.length);
      var pbA = p2PlayerBody() >>> 0;
      /* the attach TABLE as it stands now, beside the captured calls: the table holds HANDLES
         (ZAttachGeom.m_rBaseGeom) while the calls carry POINTERS, and lining them up is what
         identifies which slot is which item. */
      try {
        var bmA = tlU32(ptr(pbA), 0x9c) >>> 0;
        if (bmA) {
          var nA = tlU32(ptr(bmA), 0x14) >>> 0;
          pushLine('  attach table (ZBoneModifyBase 0x' + bmA.toString(16) + '): ' + nA +
                   ' live entr' + (nA === 1 ? 'y' : 'ies'));
          for (var ta = 0; ta < nA && ta < 12; ta++) {
            var te = ptr(bmA).add(0x18 + ta * 0x38);
            var th = tlU32(te, 0) >>> 0, tb = tlU32(te, 4) >>> 0;
            pushLine('    slot ' + ta + '  handle 0x' + th.toString(16) + '  bone ' + tb +
                     '  offset ' + te.add(0x2c).readFloat().toFixed(2) + ', ' +
                     te.add(0x30).readFloat().toFixed(2) + ', ' +
                     te.add(0x34).readFloat().toFixed(2));
          }
        }
      } catch (eT) { pushLine('  attach table: ' + eT); }
      if (p2HatAttaches.length) {
        pushLine('  HAT attaches seen: ' + p2HatAttaches.length);
        for (var ih = 0; ih < p2HatAttaches.length; ih++) {
          var rh = p2HatAttaches[ih];
          pushLine('    "' + rh.name + '" geom 0x' + rh.geom.toString(16) + ' bone ' + rh.bone +
                   ' prim ' + rh.prim + ' offset ' +
                   rh.pos.map(function (v) { return v.toFixed(2); }).join(','));
        }
      } else {
        pushLine('  no hat-named attach seen yet (ride the hat -- it may attach on use)');
      }
      var list = p2Has(cmd, 'hat') ? p2HatAttaches
                 : (p2Has(cmd, 'all') ? p2Attaches : p2MyAttaches);
      if (!list.length) {
        pushLine('  nothing captured for ' + (p2Has(cmd, 'all') ? 'other objects' : 'the player') +
                 ' -- items attach at LEVEL LOAD, so reload the level with this build');
        pushLine('  running (the hook installs at agent load). `p2 attachlog all` for the rest.');
        return;
      }
      for (var ia = 0; ia < list.length; ia++) {
        var r = list[ia];
        pushLine('  ' + (r.self === pbA ? 'PLAYER' : 'obj 0x' + r.self.toString(16)) +
                 '  geom 0x' + r.geom.toString(16) + '  prim ' + r.prim +
                 '  bone ' + r.bone + (r.name ? '  "' + r.name + '"' : ''));
        /* mirrored to the launcher log so the whole list is readable without copying the overlay */
        log('p2 attachlog: ' + (r.self === pbA ? 'PLAYER' : 'obj 0x' + r.self.toString(16)) +
            ' geom 0x' + r.geom.toString(16) + ' prim ' + r.prim + ' bone ' + r.bone +
            ' "' + r.name + '" offset ' +
            r.pos.map(function (v) { return v.toFixed(2); }).join(',') +
            ' owner 0x' + (tlU32(ptr(r.geom), 0x60) >>> 0).toString(16));
        pushLine('      offset ' + r.pos.map(function (v) { return v.toFixed(2); }).join(', ') +
                 '   ctrl 0x' + r.ctrl.toString(16) + '  draw ' + r.draw + '  dyn ' + r.dyn +
                 '  parent 0x' + r.parent.toString(16));
        pushLine('      cen ' + r.cen.map(function (v) { return v.toFixed(1); }).join(',') +
                 '  size ' + r.size.map(function (v) { return v.toFixed(1); }).join(',') +
                 '  radius ' + r.rad.toFixed(1));
      }
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'pal')) {
      if (!p2PalOn) {
        /* WITH THE CLONE OFF. Its palette uploads are indistinguishable from the player's in this
           hook, so with it running its own range lands in the same min/max and the answer is
           meaningless rather than merely noisy. */
        if (p2Follow) {
          pushLine('p2 pal: run `p2 follow off` first -- the clone uploads a palette too, and');
          pushLine('  this hook cannot tell the two apart, so its range would include both.');
          return;
        }
        if (!p2PalInstall()) { pushLine('p2 pal: no D3D device yet'); return; }
        p2PalOn = 1; p2PalN = 0;
        pushLine('p2 pal: measuring the palette. JUMP A FEW TIMES, then run `p2 pal` again.');
        return;
      }
      p2PalOn = 0;
      if (!p2PalN) { pushLine('p2 pal: no palette uploads seen at all'); return; }
      var travel = p2PalHi - p2PalLo, ctravel = p2PalCHi - p2PalCLo;
      pushLine('p2 pal: ' + p2PalN + ' uploads, slot0 Ty ' + p2PalLo.toFixed(2) + ' .. ' +
               p2PalHi.toFixed(2));
      pushLine('  TRUE vertical travel ' + travel.toFixed(2) + ' world units');
      pushLine('  collision proxy travel ' + ctravel.toFixed(2) + ' over the same uploads');
      if (ctravel > 1) {
        pushLine('  => scale = ' + (travel / ctravel).toFixed(3) +
                 '   (`p2 jump ' + (travel / ctravel).toFixed(2) + '`)');
      }
      if (ctravel <= 20) {
        pushLine('  NOTE: the proxy barely moved -- no real jump in that window, so ignore this.');
      }
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'gy')) {
      var gn = p2Nums(cmd);
      p2GyLog = gn.length ? (gn[0] | 0) : 400;
      p2GyFrame = 0;
      pushLine('p2 gy: logging the ground-anim fields for ' + p2GyLog + ' frames');
      pushLine('  JUMP NOW -- logs every frame where anything is non-zero, plus one per second');
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'jump')) {
      /* The ratio between the collision proxy's travel and the player's TRUE travel.
         the earlier note here claimed this scaled "the pelvis rise, m_pBoneModify +0x2ec" --
         wrong on both counts: m_pBoneModify is a ZBoneModifyBase, so +0x2dc..+0x2f0 is
         m_vSize/m_vCenter, a BOUNDING BOX, not a bone. What is actually being scaled is
         (p2JumpBase - player[+0x628]), a cached-collision quantity whose units are not world
         units. `p2 pal` measures the real travel at the GPU and prints the scale to set here. */
      var jv = p2Nums(cmd);
      if (!jv.length) {
        pushLine('p2 jump: scale ' + p2JumpScale + '  (peak applied so far ' +
                 p2JumpMax.toFixed(1) + ')  -- try `p2 jump 5`');
        return;
      }
      p2JumpScale = jv[0];
      p2JumpMax = 0;
      pushLine('p2 jump: scale = ' + p2JumpScale + ' -- jump and watch the clone');
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'lift')) {
      /* ISOLATE THE QUESTION: can writing Y lift the clone AT ALL?
         The jump wiring applied a peak of only 17.1 units and nothing visible happened -- but
         before tuning that number I need to know whether the geom's Y can move the body
         vertically. `p2 place 300` moved it horizontally, yet the PLAYER's own geom carries
         m_vPos = 0,0,0, so a character's visual height demonstrably does NOT come from its geom
         position, and ours may be the same. A constant offset settles it in one step:

             p2 lift 200     hold the clone 200 units above the player
             p2 lift 0       back to ground level

         If a 200-unit offset does not visibly raise it, the geom Y is not the lever and the jump
         has to be driven through the bones instead. */
      var lv = p2Nums(cmd);
      if (!lv.length) {
        pushLine('p2 lift: current Y offset ' + p2FollowOfs[1] + '  (`p2 lift 200`, `p2 lift 0`)');
        return;
      }
      p2FollowOfs[1] = lv[0];
      pushLine('p2 lift: Y offset = ' + p2FollowOfs[1] + ' -- look at the clone');
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'yaw')) {
      var y = p2Nums(cmd);
      if (!y.length) { pushLine('p2 yaw: currently ' + p2YawOff + ' degrees'); return; }
      p2YawOff = y[0];
      pushLine('p2 yaw: facing offset = ' + p2YawOff + ' degrees');
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'mirror')) {
      p2YawFlip = !p2YawFlip;
      pushLine('p2 mirror: handedness ' + (p2YawFlip ? 'FLIPPED' : 'normal'));
      return;
    }
    if (name === 'p2' && p2Sub(cmd, 'swap')) {
      p2Swap = !p2Swap;
      pushLine('p2 swap: axis swap ' + (p2Swap ? 'ON (det -1, solid)' : 'OFF (inside-out)'));
      return;
    }
    if (name === 'p2' && /^p2\s+atload/i.test(cmd)) {
      var nth = parseInt((cmd.split(/\s+/)[2] || '2000'), 10) || 2000;
      globalThis.p2AtLoad = calcSeen + nth;        // relative: calcSeen never resets
      pushLine('p2 atload: armed for ' + nth + ' props into the next load (counter is at ' +
               calcSeen + ', firing at ' + globalThis.p2AtLoad + ')');
      pushLine('  now `load custom claude level` (or reload) and watch hooks.log');
      pushLine('  ⚠ one-shot, on the engine load thread -- it may take the load down');
      return;
    }
    if (name === 'p2' && /^p2\s+draw/i.test(cmd)) {
      /* Ask the engine to make a geom drawable, through its own assigner. `p2 draw` uses the last
         body `p2 spawn` built; `p2 draw 0x...` takes any geom, so a known-good one (an enemy's)
         can be used as the control -- if the call works on that and not on ours, the difference is
         our body, which is the thing worth knowing. */
      if (/\blist\b/i.test(cmd)) {
        try {
          var node = ptr(tlU32(0x8dad10, 0) >>> 0), k = 0;
          pushLine('draw factories (the chain at 0x8dad10):');
          while (!node.isNull() && k < 24) {
            pushLine('  ' + k + '  node ' + node + '  handler 0x' +
                     (tlU32(node, 4) >>> 0).toString(16));
            node = ptr(tlU32(node, 0) >>> 0); k++;
          }
          if (!k) pushLine('  (empty -- no level loaded?)');
        } catch (e) { pushLine('p2 draw list: ' + e); }
        return;
      }
      pushLine('p2 draw: assigner seen ' + drawSeen + ' time(s)' +
               (drawThis ? ('; renderer ' + drawThis + ', arg2 ' + drawArg2) : '; NOT captured yet'));
      if (!drawThis) {
        pushLine('  nothing captured -- load (or reload) a level, that is when it runs');
        return;
      }
      var mg = /0x([0-9a-f]{5,})/i.exec(cmd);
      var gd = mg ? ptr(parseInt(mg[1], 16)) : (p2Last && p2Last.gA ? p2Last.gA : null);
      if (!gd) { pushLine('  no geom: run `p2 spawn` first, or pass one as 0x...'); return; }
      /* `p2 draw trace` -- WHICH factory took it, and where did it die?
         With prim and radius filled, the call reached `access violation accessing 0x10`: a null+0x10
         dereference INSIDE the chain, which means a handler accepted our geom (the owner really is
         a ZFFActor, a drawable kind) and then the entry construction read a member our bare actor
         does not have. Hooking all eight handlers makes that readable rather than inferred: the last
         one entered without leaving is the one that died, and the exception handler names the
         faulting instruction so it can be decompiled. */
      var traceList = [];
      if (/\btrace\b/i.test(cmd)) {
        var HND = [0x474f90, 0x4c2750, 0x4c26c0, 0x4c1a30, 0x4bd210, 0x4c0620, 0x4bd460, 0x4bd2b0];
        var depthT = { n: 0 };
        HND.forEach(function (h, i) {
          try {
            traceList.push(Interceptor.attach(ptr(dcva(h)), {
              onEnter: function () { depthT.n++; pushLine('  -> handler[' + i + '] 0x' + h.toString(16)); },
              onLeave: function (r) { depthT.n--; pushLine('  <- handler[' + i + '] ret ' + r); }
            }));
          } catch (e) { }
        });
        try {
          var shown = { done: false };
          Process.setExceptionHandler(function (det) {
            if (!shown.done) {
              shown.done = true;
              /* ninja.exe is based at 0x400000 and not relocated, so pc reads as the VA to
                 decompile directly. */
              var pcS = det.context ? ('' + det.context.pc) : '?';
              var adS = (det.memory && det.memory.address) ? ('' + det.memory.address) : '?';
              pushLine('  !! ' + det.type + '  pc=' + pcS + '  touched=' + adS);
            }
            return false;                       // let it propagate, so frida still reports it
          });
        } catch (e) { }
        pushLine('p2 draw trace: eight handlers hooked, calling the assigner');
      }
      try {
        /* THE FIELD THE FACTORIES ACTUALLY JUDGE. Seven of the eight handlers do:
               if (!params->geom) reject;  res = geom->+0x60;  if (!res) <default>;
               type = res->vtable[12]();   if ((type & MASK) == EXPECTED) claim it;
           so +0x60 -- a resource/description object that reports its own kind -- is what decides
           whether anything will draw this geom. The geom constructor (0x431cd0) memsets it to 0,
           which is exactly the state a factory-built body is left in: no resource, no handler, no
           draw entry, invisible. Nothing we were setting (prim at +0x68, control bits at +0x3c)
           was ever the deciding field.

           `p2 draw player` lends it the LIVE PLAYER's resource, which is the right one for a ninja
           body and is known-good by construction, since the engine is drawing the player with it. */
        if (/\bplayer\b/i.test(cmd)) {
          /* ⚠ THIS CRASHED THE GAME (2026-10-19, the author: "game closed when i did draw player").
             Lending the player's resource does get the geom past the factories -- and then the
             renderer draws it, and a bare 0x70-byte factory geom has none of the character state
             the skinned path dereferences. The crash is in the DRAW, not in the assignment, so no
             try/catch can hold it. Compare the two geoms first (`p2 geom cmp`) and fill in what is
             missing; `force` is here only to repeat the experiment deliberately. */
          if (!/\bforce\b/i.test(cmd)) {
            pushLine('  ⚠ refusing: this crashed the game once already. Lending the resource gets');
            pushLine('    past the factories, then the renderer dereferences character state a');
            pushLine('    bare factory geom does not have.');
            pushLine('    `p2 geom cmp` shows what our body is missing. `p2 draw player force`');
            pushLine('    repeats it anyway.');
            return;
          }
          var ggd = tlU32(0x86382c, 0), pld = ggd ? tlU32(ggd, 0xa2c) : 0;
          if (!pld) { pushLine('  no live player to borrow a resource from'); return; }
          var pgd = ptr(tlU32(ptr(pld), 4) >>> 0);
          var res = tlU32(pgd, 0x60) >>> 0;
          pushLine('  player geom ' + pgd + ' resource 0x' + res.toString(16) +
                   ' prim=' + (tlU32(pgd, 0x68) >>> 0));
          if (!res) { pushLine('  the player has no resource either -- not in a level?'); return; }
          gd.add(0x60).writeU32(res);
          gd.add(0x68).writeU32(tlU32(pgd, 0x68) >>> 0);
          pushLine('  lent it to our geom (+0x60 resource and +0x68 prim)');
        }
        pushLine('  geom ' + gd + ' before: draw=' + gd.add(0x58).readU16() +
                 ' res=0x' + (tlU32(gd, 0x60) >>> 0).toString(16) +
                 ' ctrl=0x' + (tlU32(gd, 0x3c) >>> 0).toString(16) +
                 ' prim=' + (tlU32(gd, 0x68) >>> 0));
        /* +0x60 is the OWNER back-pointer (the factories ask owner->vtable[12]() for its kind), so
           a null one means the geom belongs to nothing and no handler can classify it. */
        if ((tlU32(gd, 0x60) >>> 0) === 0) {
          pushLine('  ⚠ no owner at +0x60 -- no factory can classify this geom. Refusing.');
          return;
        }
        /* A geom with no mesh and no volume is what the renderer died on last time: once an entry
           is in the active list the draw runs, and that is past the point any try/catch helps. */
        if (!/\bforce\b/i.test(cmd) &&
            ((tlU32(gd, 0x68) >>> 0) === 0 || (tlU32(gd, 0x4c) >>> 0) === 0)) {
          pushLine('  ⚠ refusing: prim=' + (tlU32(gd, 0x68) >>> 0) + ' radius=0x' +
                   (tlU32(gd, 0x4c) >>> 0).toString(16) + '.');
          pushLine('    Handing the renderer a geom with no mesh or no volume is how it crashed');
          pushLine('    before. Run `p2 fill` first, or `p2 draw force` to insist.');
          return;
        }
        var entry = new NativeFunction(ptr(dcva(0x46ee30)), 'pointer',
                                       ['pointer', 'pointer', 'pointer'], 'thiscall')(
                      drawThis, gd, drawArg2);
        pushLine('  assigner -> entry ' + entry + '   draw now = ' + gd.add(0x58).readU16());
        if (entry.isNull()) {
          pushLine('  NO FACTORY RECOGNISED IT: FUN_0046ede0 walked the chain and none took the');
          pushLine('  geom, so this body can never be drawn as it stands (`p2 draw list` shows');
          pushLine('  the handlers). That is the wall, stated exactly.');
        }
      } catch (e) {
        pushLine('p2 draw: threw ' + e);
      } finally {
        /* the trace hooks sit on functions the renderer calls constantly -- they come off whatever
           happened, or the console would spam and slow every frame */
        traceList.forEach(function (l) { try { l.detach(); } catch (e2) { } });
        if (traceList.length) pushLine('  (trace hooks removed)');
      }
      return;
    }
    if (name === 'p2' && /^p2\s+spawn/i.test(cmd)) {
      /* THE DYNAMIC-ACTOR PATH. Characters do NOT come from the static-prop/handle-table machinery
         that every duplicate attempt has asserted in -- they come from this factory, which is the
         one route this project has ever built a living actor through. */
      /* ⚠ THE BODY CLASS IS ZLNKOBJ, NOT ZFFActor. `p2 actor` on a live level showed the engine's
         own character bodies are vtable 0x77c124 = ZLNKOBJ and 0x77a50c = ZIKLNKOBJ (RTTI-read),
         each carrying a bone modifier at +0x9c -- while the ZFFActor we were building has none and
         can never be drawn. ZFFActor is the game-LOGIC actor; ZLNKOBJ is the skinned, renderable
         object, which is also what the symbols say: ZLNKOBJ::SetAnimCollectionProperty,
         ZBoneModifyBase::GetBones(ZLNKOBJ*), ConnectPhysicsLinkage, CalcShadowProjectPlane. */
      var wantActor = /\bactor\b/i.test(cmd);
      var wantLnk = /\blnk\b|\blink\b|\bchar\b/i.test(cmd);
      var typeId = wantLnk ? 0x200006 : (wantActor ? 0x2007fa : 0x2003e8);
      var wantVt = wantLnk ? 0x77c124 : (wantActor ? 0x78adf4 : 0x79038c);
      /* ⚠ 0x4fcad0 IS `ZGROUP::CreateGeom(const char*, uint, bool) -> ZGEOM*` -- the signature
         matches exactly -- so its `this` is the GROUP the new object is created INSIDE.

         And the context the permanent watch captures is whatever made the natural call: RTTI says
         vtable 0x7a27cc is **ZFFItem**, a thrown item. So every body built so far was parented to a
         shuriken's group, which is transient and in nobody's scene lists. That single fact explains
         `register -> 0`, `dynId = 0`, and nothing ever rendering.

         So create it in the ROOM instead: the main room is a **ZROOM** (vtable 0x777e14, RTTI-read)
         and ZROOM derives from ZGROUP, so it is a valid `this`. `p2 spawn item` keeps the old
         behaviour for comparison. */
      var p2Factory = null, p2FactoryWhat = '';
      if (!/\bitem\b/i.test(cmd)) {
        var gR = tlU32(0x863810, 0), pR = gR ? tlU32(gR, 0xa8) : 0;
        var mrR = pR ? tlU32(pR, 0x98) >>> 0 : 0;
        if (mrR && (tlU32(ptr(mrR), 0) >>> 0) === 0x777e14) {
          p2Factory = ptr(mrR);
          p2FactoryWhat = 'the main room (ZROOM)';
        } else if (mrR) {
          pushLine('p2 spawn: main room 0x' + mrR.toString(16) + ' is not a ZROOM (vtable 0x' +
                   (tlU32(ptr(mrR), 0) >>> 0).toString(16) + ') -- falling back to the item group');
        }
      }
      if (!p2Factory) {
        p2Factory = mpFactoryThis;
        p2FactoryWhat = 'a captured ZFFItem group (transient -- this is the old, broken parent)';
      }
      if (!p2Factory) {
        pushLine('p2 spawn: no group to create in -- load a level (or throw a shuriken for `item`).');
        return;
      }
      pushLine('p2 spawn: creating inside ' + p2FactoryWhat);
      try { log('p2 spawn: group ' + p2Factory + ' = ' + p2FactoryWhat); } catch (e) { }
      var fvt = tlU32(p2Factory, 0) >>> 0, flock = -1;
      try { flock = p2Factory.add(0x28).readU8(); } catch (e) { }
      pushLine('p2 spawn: factory ' + p2Factory + ' vt=0x' + fvt.toString(16) +
               ' lock=' + flock + '  (' + ((Date.now() - mpFactoryAt) / 1000).toFixed(1) + 's ago)');
      /* The allocator at 0x45c4e0 asserts if byte[this+0x28] is non-zero -- a guard measured on the
         ITEM group. A ZROOM is a different object, so its +0x28 may legitimately hold something;
         report it and let `force` go ahead rather than refusing a room out of hand. */
      if (!fvt) { pushLine('  no vtable on that group -- refusing'); return; }
      if (flock !== 0 && !/\bforce\b/i.test(cmd)) {
        pushLine('  this group has byte[+0x28] = ' + flock + '. On the item group that means the');
        pushLine('  allocator would assert. On a ZROOM it may be an ordinary field -- `p2 spawn');
        pushLine('  force` tries it anyway (the attempt is caught and the gate restored).');
        return;
      }
      /* ⚠ THE GATE MUST BE PUT BACK. [0x883ffc] is the allocator's own re-entrancy flag: it sets it
         on the way in and clears it on the way out. When a type it will not build makes it assert,
         the int3 aborts BEFORE the clear, so the flag stays 1 and every later allocation -- ours and
         possibly the engine's -- is refused. That is what happened live: one ZFFPlayer attempt left
         `gate=1` and then even `p2 spawn actor` would not run. Our own failed call has no business
         leaving engine state dirty, so each attempt restores it. */
      function p2Alloc(tid, label, vtWant) {
        var before = -1; try { before = ptr(0x883ffc).readU8(); } catch (e) { }
        if (before !== 0) { pushLine('  gate [0x883ffc]=' + before + ' before we start -- cleaning it');
          try { ptr(0x883ffc).writeU8(0); } catch (e) { } }
        var nm3 = Memory.allocUtf8String(label);
        p2Keep.push(nm3);
        try {
          var b = new NativeFunction(dcva(0x4fcad0), 'pointer',
                                     ['pointer', 'pointer', 'uint32', 'uint32'], 'thiscall')(
                    p2Factory, nm3, tid, 1);
          if (!b || b.isNull()) { pushLine('  ' + label + ' (0x' + tid.toString(16) + '): the factory returned null'); return null; }
          p2Keep.push(b);
          var vt = tlU32(b, 0) >>> 0;
          pushLine('  ' + label + ' (0x' + tid.toString(16) + '): built ' + b + ' vtable 0x' +
                   vt.toString(16) + (vt === vtWant ? '  <-- a REAL ' + label : ''));
          return b;
        } catch (e) {
          pushLine('  ' + label + ' (0x' + tid.toString(16) + '): refused -- ' + e);
          var after = -1; try { after = ptr(0x883ffc).readU8(); } catch (e2) { }
          if (after !== 0) {
            try { ptr(0x883ffc).writeU8(0); pushLine('    gate was left at ' + after + ', restored to 0'); }
            catch (e3) { pushLine('    gate stuck at ' + after + ' and could not be restored'); }
          }
          return null;
        }
      }
      /* Try the real player type first -- that is the goal -- and fall back to the proven actor in
         the SAME command, so a refusal costs nothing. `p2 spawn actor` skips straight to the body
         we know builds. */
      /* ZLNKOBJ first by default now: it is the class the engine actually renders characters with.
         `p2 spawn actor` and `p2 spawn lnk` pin one explicitly. */
      var plan = wantLnk ? [[0x200006, 'ZLNKOBJ', 0x77c124]]
               : wantActor ? [[0x2007fa, 'ZFFActor', 0x78adf4]]
               : [[0x200006, 'ZLNKOBJ', 0x77c124],
                  [0x2003e8, 'ZFFPlayer', 0x79038c],
                  [0x2007fa, 'ZFFActor', 0x78adf4]];
      var body3 = null;
      for (var pi = 0; pi < plan.length && !body3; pi++) {
        body3 = p2Alloc(plan[pi][0], plan[pi][1], plan[pi][2]);
      }
      if (!body3) { pushLine('p2 spawn: nothing could be built'); return; }
      try {
        var reg3 = new NativeFunction(dcva(0x4fa8b0), 'uint32', ['pointer', 'pointer'],
                                      'thiscall')(p2Factory, body3);
        pushLine('p2 spawn: register -> ' + reg3);
        var bg3 = tlU32(body3, 4) >>> 0;
        pushLine('p2 spawn: geom 0x' + bg3.toString(16) +
                 (bg3 ? ('  res=0x' + (tlU32(ptr(bg3), 0x60) >>> 0).toString(16) +
                         ' prim=' + (tlU32(ptr(bg3), 0x68) >>> 0) +
                         ' draw=' + ptr(bg3).add(0x58).readU16()) : '  (none)'));
        p2Last = { group: p2FactoryWhat,
                   gA: bg3 ? ptr(bg3) : null, gB: bg3 ? ptr(bg3) : null,
                   mA: body3, mB: body3, base: 0, slotA: 0, slotB: 0 };
        pushLine('  now `p2 geom cmp`, then `p2 fill` -- prim/radius/centre are the empty ones');
      } catch (e) {
        pushLine('p2 spawn: registration threw ' + e);
      }
      return;
    }
    if (name === 'p2' && /^p2\s+fill/i.test(cmd)) {
      /* Give the body the geometry fields it is missing, measured by `p2 geom cmp` against the live
         player (ours vs the player's, 2026-10-19):

             +0x30..0x38  centre      0            <- culling reads this
             +0x40..0x48  extents     0
             +0x4c        radius      0            <- a zero-radius geom has no volume at all
             +0x54        ?           0  (player 0x2ea)
             +0x68        PrimId      0            <- NO MESH. The player's is 0x12ab = 4779.

         ⚠ +0x60 IS NOT COPIED, and must never be. It is the OWNER back-pointer, not a mesh
         resource: ours already points at our own ZFFActor, and the draw factories call
         owner->vtable[12]() to ask what kind of entity the geom belongs to. Overwriting it with the
         player's object is exactly what crashed the game -- it had the engine build a player-shaped
         draw entry for a geom that is not the player's.

         This only writes plain fields, so it cannot crash on its own; `p2 draw` afterwards is the
         step that hands it to the renderer. */
      var pgf = (function () {
        var g3 = tlU32(0x86382c, 0), p3 = g3 ? tlU32(g3, 0xa2c) : 0;
        return p3 ? ptr(tlU32(ptr(p3), 4) >>> 0) : null;
      })();
      var ogf = p2Last && p2Last.gA ? p2Last.gA : null;
      if (!pgf) { pushLine('p2 fill: no live player to measure against'); return; }
      if (!ogf) { pushLine('p2 fill: no body yet -- `p2 spawn` first'); return; }
      try {
        var copied = [];
        [0x30, 0x34, 0x38, 0x40, 0x44, 0x48, 0x4c, 0x54, 0x68].forEach(function (o) {
          var v = tlU32(pgf, o) >>> 0;
          ogf.add(o).writeU32(v);
          copied.push('+0x' + o.toString(16));
        });
        /* the centre should be where the BODY is, not where the player is, or culling puts it in
           the wrong place entirely; position lives at +0x24 */
        for (var c = 0; c < 3; c++) {
          ogf.add(0x30 + c * 4).writeFloat(tlF32(ogf, 0x24 + c * 4));
        }
        pushLine('p2 fill: copied ' + copied.join(' ') + ' from the player, centre set from +0x24');
        pushLine('  prim now ' + (tlU32(ogf, 0x68) >>> 0) + '  radius 0x' +
                 (tlU32(ogf, 0x4c) >>> 0).toString(16) +
                 '  owner 0x' + (tlU32(ogf, 0x60) >>> 0).toString(16) + ' (untouched)');
        if (/\bctrl\b/i.test(cmd)) {
          ogf.add(0x3c).writeU32(tlU32(pgf, 0x3c) >>> 0);
          pushLine('  m_lControl also copied: 0x' + (tlU32(ogf, 0x3c) >>> 0).toString(16));
        } else {
          pushLine('  m_lControl left alone (ours 0x' + (tlU32(ogf, 0x3c) >>> 0).toString(16) +
                   ', player 0x' + (tlU32(pgf, 0x3c) >>> 0).toString(16) +
                   ') -- `p2 fill ctrl` copies it too');
        }
        pushLine('  then `p2 draw` (NOT `draw player`) to ask for a draw entry');
      } catch (e) {
        pushLine('p2 fill: threw ' + e);
      }
      return;
    }
    if (name === 'p2' && /^p2\s+anim/i.test(cmd)) {
      /* PLAY A REAL CLIP ON OUR BODY, using a header the ENGINE supplied.
         Clips play by Animation::Header POINTER, never by name -- every name tried through
         ActivatePoseAnim returned null. Capturing the engine's own ActivateAnim calls
         (Tools/anim_header_capture.py) showed the player and a 57-bone ZFFActor both animating out
         of collection 0x173acd58, which is the very collection `p2 build` lends our body:

             body 0x385161f8 vt 0x79038c (player) bones 57 coll 0x173acd58 header .. arg 0x801
             body 0x38510754 vt 0x78adf4          bones 57 coll 0x173acd58 header .. arg 0x1

         Header addresses differ per session, so `mpAnimSeen` below captures them live instead of
         hardcoding one. This replays a captured (header, arg) pair on our body through
         ZLNKOBJ::ActivateAnim, vtable slot 101.

             p2 anim            replay the newest captured clip
             p2 anim list       show what has been captured
             p2 anim 0x<hdr>    a specific header */
      if (!mpAnimSeen.length) {
        pushLine('p2 anim: no clip captured yet. Walk around / let a character move, then retry.');
        pushLine('  (the agent watches ActivateAnim on bodies whose bone count matches ours)');
        return;
      }
      if (/\blist\b/i.test(cmd)) {
        pushLine('p2 anim: ' + mpAnimSeen.length + ' captured clip(s), newest last:');
        mpAnimSeen.slice(-8).forEach(function (c) {
          pushLine('  header ' + c.hdr + '  arg 0x' + c.arg.toString(16) +
                   '  from a ' + c.bones + '-bone body');
        });
        return;
      }
      var an = p2Last && p2Last.mA ? p2Last.mA : null;
      if (!an) { pushLine('p2 anim: nothing built -- `p2 build` first'); return; }
      var anvt = tlU32(an, 0) >>> 0;
      if (anvt !== 0x77c124) { pushLine('p2 anim: not a ZLNKOBJ (0x' + anvt.toString(16) + ')'); return; }
      var pick = mpAnimSeen[mpAnimSeen.length - 1];
      var mh = /0x([0-9a-f]{6,})/i.exec(cmd);
      if (mh) {
        var wantH = '0x' + mh[1];
        for (var ai = 0; ai < mpAnimSeen.length; ai++) {
          if (mpAnimSeen[ai].hdr.toLowerCase() === wantH.toLowerCase()) { pick = mpAnimSeen[ai]; break; }
        }
      }
      pushLine('p2 anim: body ' + an + ' bones ' + (tlU32(an, 0x18) >>> 0) +
               '  clip ' + pick.hdr + ' arg 0x' + pick.arg.toString(16) +
               ' (from a ' + pick.bones + '-bone body)');
      try {
        log('p2 anim: ActivateAnim(' + pick.hdr + ', 0x' + pick.arg.toString(16) + ') on ' + an);
        var anFn = ptr(anvt).add(101 * 4).readPointer();
        var anRet = new NativeFunction(anFn, 'pointer', ['pointer', 'pointer', 'int'], 'thiscall')(
                      an, ptr(pick.hdr), pick.arg);
        log('p2 anim: returned ' + anRet);
        pushLine('  ActivateAnim -> ' + anRet +
                 (anRet.isNull() ? '   (null -- refused)' : '   *** PLAYING ***'));
        var ang = tlU32(an, 4) >>> 0;
        if (ang) pushLine('  geom draw=' + ptr(ang).add(0x58).readU16() +
                          '  control 0x' + (tlU32(ptr(ang), 0x3c) >>> 0).toString(16));
      } catch (e) {
        pushLine('p2 anim: threw ' + e);
        try { log('p2 anim: threw ' + e); } catch (e2) { }
      }
      return;
    }
    if (name === 'p2' && /^p2\s+pose/i.test(cmd)) {
      /* POSE THE SKELETON. `p2 build` gives the body 57 bones via ClassInit, but nothing has ever
         posed them -- and a skinned mesh whose bone matrices were never filled draws nothing, which
         is the leading explanation for a body that is otherwise indistinguishable from a real one
         (its geom state now matches a live tengu's almost exactly, draw=0 included -- real bodies
         read draw=0 too).

         Slot 107 is the one that needs no animation header:
             ZPoseAnim* ZLNKOBJ::ActivatePoseAnim(char* name, float, uint, float)
         and the binary carries a "Std_Pose" string. Slot 101 ActivateAnim wants an
         Animation::Header* instead, which has to come from somewhere -- this does not.

             p2 pose              ActivatePoseAnim("Std_Pose", 1, 0, 0)
             p2 pose <name>       another pose name
             p2 pose bones        re-run InitObjMatBone (slot 91) instead */
      var po = p2Last && p2Last.mA ? p2Last.mA : null;
      if (!po) { pushLine('p2 pose: nothing built -- `p2 build` first'); return; }
      var povt = tlU32(po, 0) >>> 0;
      if (povt !== 0x77c124 && povt !== 0x77a50c) {
        pushLine('p2 pose: not a link object (vtable 0x' + povt.toString(16) + ')'); return;
      }
      var poBone = tlU32(po, 0x9c) >>> 0;
      pushLine('p2 pose: body ' + po + '  bones 0x' + poBone.toString(16) +
               '  count ' + (tlU32(po, 0x18) >>> 0));
      if (!poBone) { pushLine('  no bone modifier -- `p2 build` did not finish'); return; }
      try {
        if (/\bbones\b/i.test(cmd)) {
          var fnB = ptr(povt).add(91 * 4).readPointer();
          try { log('p2 pose: calling slot 91 InitObjMatBone on ' + po); } catch (e) { }
          new NativeFunction(fnB, 'void', ['pointer'], 'thiscall')(po);
          pushLine('  InitObjMatBone done, bones now 0x' + (tlU32(po, 0x9c) >>> 0).toString(16));
          return;
        }
        /* Try a SET of names in one run: a round trip per guess costs the author a relaunch, and the
           naming convention is a path ("/Special_moves/SnowBoss/RoofPose" is a string in the
           binary) while "Std_Pose" is another. Stops at the first that resolves. */
        var poNames = ['Std_Pose', '/Std_Pose', 'Stand', '/Movement/Stand/Normal',
                       '/Movement/Stand', '/TenguWanderer/Stand'];
        var pm = /pose\s+([A-Za-z0-9_\/]+)/.exec(cmd);
        if (pm && pm[1].toLowerCase() !== 'bones') poNames = [pm[1]];
        var fnP = ptr(povt).add(107 * 4).readPointer();
        var rng2 = Process.findRangeByAddress(fnP);
        if (!rng2 || rng2.protection.indexOf('x') < 0) {
          pushLine('  slot 107 does not point at code (' + fnP + ') -- refusing'); return;
        }
        var poFn = new NativeFunction(fnP, 'pointer',
                                      ['pointer', 'pointer', 'float', 'uint32', 'float'],
                                      'thiscall');
        var poRet = ptr(0), poName = null;
        for (var pn = 0; pn < poNames.length; pn++) {
          var poStr = Memory.allocUtf8String(poNames[pn]);
          p2Keep.push(poStr);
          try { log('p2 pose: trying ActivatePoseAnim("' + poNames[pn] + '")'); } catch (e) { }
          var r2 = poFn(po, poStr, 1.0, 0, 0.0);
          pushLine('  "' + poNames[pn] + '" -> ' + r2 + (r2.isNull() ? '' : '   *** POSED ***'));
          if (!r2.isNull()) { poRet = r2; poName = poNames[pn]; break; }
        }
        try { log('p2 pose: result ' + poRet + ' from ' + poName); } catch (e) { }
        if (poRet.isNull()) {
          pushLine('  none of those names are in its collection');
        }
        var pg2 = tlU32(po, 4) >>> 0;
        if (pg2) pushLine('  geom draw=' + ptr(pg2).add(0x58).readU16() +
                          '  control 0x' + (tlU32(ptr(pg2), 0x3c) >>> 0).toString(16));
      } catch (e) {
        pushLine('p2 pose: threw ' + e);
        try { log('p2 pose: threw ' + e); } catch (e2) { }
      }
      return;
    }
    if (name === 'p2' && /^p2\s+build/i.test(cmd)) {
      /* ONE ATOMIC BUILD. Everything, inside a single synchronous console tick.

         Why: with the body created in the main room (ZROOM) rather than a thrown item's group, the
         engine's own per-frame traversal finally reaches it -- the log proved it ("slot 62
         RETURNED -- it did not crash", then the process ended 31ms later, i.e. on the next frame).
         So the stepwise route cannot work here: between `p2 spawn` and `p2 init 62` the engine
         walks a half-built object and faults. Our own samurai recipe says the same thing --
         finish it "inside the same synchronous call, before returning control to the game loop".

         Order matters: the mesh and the animation metadata go on BEFORE ClassInit, so the skeleton
         is built against a complete object, and the geom's render state is copied from a real body
         immediately after, before the frame ends. */
      var bG = tlU32(0x863810, 0), bP = bG ? tlU32(bG, 0xa8) : 0;
      var bRoom = bP ? tlU32(bP, 0x98) >>> 0 : 0;
      var bRoomWhat = 'the main room';
      /* `p2 build pr` -- THE PLAYER'S ROOM, which is NOT "the main room": measured, they are
         different ZROOM objects in the same level, and a geom created in the wrong one is never
         reached by the render traversal. ZGROUP::CreateGeom's `this` IS the group the geom is
         created inside, so this decides everything downstream. */
      if (p2Has(cmd, 'pr')) {
        var prRoom = p2PlayerRoom();
        if (prRoom) {
          pushLine('p2 build: player room 0x' + prRoom.toString(16) + ' (main room was 0x' +
                   bRoom.toString(16) + ')' + (prRoom === bRoom ? '  -- SAME' : '  -- DIFFERENT'));
          bRoom = prRoom; bRoomWhat = "the PLAYER's room";
        } else {
          pushLine('p2 build: could not resolve the player room -- using the main room');
        }
      }
      if (!bRoom || (tlU32(ptr(bRoom), 0) >>> 0) !== 0x777e14) {
        pushLine('p2 build: no room (ZROOM) -- load a level first'); return;
      }
      /* a live body to copy the animation metadata and render state from */
      var bT = null;
      try {
        var bl = (globalThis.__mpActors ? globalThis.__mpActors(8) : []) || [];
        for (var bi = 0; bi < bl.length; bi++) {
          if ((tlU32(ptr(bl[bi]), 0) >>> 0) === 0x77c124) { bT = ptr(bl[bi]); break; }
        }
      } catch (e) { }
      /* FALL BACK TO THE PLAYER. Requiring a live ZLNKOBJ in the level made the whole
         sequence fail right after a level restart -- the actor sweep walks memory a few MB a
         frame and has not found one yet. The player shares the ZLNKOBJ layout exactly (its bones
         read from +0x18, its anim collection from +0x88), so it can supply every template field. */
      if (!bT) {
        var pbT = p2PlayerBody();
        if (pbT && (tlU32(ptr(pbT), 4) >>> 0)) {
          bT = ptr(pbT);
          pushLine('p2 build: no live ZLNKOBJ -- using the PLAYER as the template');
        }
      }
      if (!bT) { pushLine('p2 build: no template body and no live player'); return; }
      var bTG = ptr(tlU32(bT, 4) >>> 0);
      /* THE BODY PRIM COMES FROM THE LIVE PLAYER. 4779 is a LEVEL ASSET -- the spare ninja
         body prim the custom level carries -- so hardcoding it meant the body could only ever
         appear in that level, which is useless for server multiplayer. The player's own geom
         carries the right one (`p2 geom cmp` reads +0x68 = 0x12ab on the player too), so reading
         it off the player is correct in every level and identical in the custom one. */
      var bPrim = 4779, bPrimWhy = 'the 4779 fallback';
      try {
        var pbP = p2PlayerBody();
        var pgP = pbP ? tlU32(ptr(pbP), 4) >>> 0 : 0;
        var ppP = pgP ? tlU32(ptr(pgP), 0x68) >>> 0 : 0;
        if (ppP) { bPrim = ppP; bPrimWhy = "the live player's geom"; }
      } catch (e) { }
      var bNums = p2Nums(cmd);
      if (bNums.length) { bPrim = bNums[0] | 0; bPrimWhy = 'you asked for it'; }
      try { log('p2 build: room 0x' + bRoom.toString(16) + ' template ' + bT + ' prim ' + bPrim); }
      catch (e) { }
      try {
        var bGate = -1; try { bGate = ptr(0x883ffc).readU8(); } catch (e) { }
        if (bGate !== 0) { try { ptr(0x883ffc).writeU8(0); } catch (e) { } }
        var bName = Memory.allocUtf8String('P2Body');
        p2Keep.push(bName);
        var body = new NativeFunction(dcva(0x4fcad0), 'pointer',
                                      ['pointer', 'pointer', 'uint32', 'uint32'], 'thiscall')(
                     ptr(bRoom), bName, 0x200006, 1);
        if (!body || body.isNull()) { pushLine('p2 build: CreateGeom returned null'); return; }
        p2Keep.push(body);
        var bvt = tlU32(body, 0) >>> 0;
        var bgeom = tlU32(body, 4) >>> 0;
        try { log('p2 build: created ' + body + ' vt 0x' + bvt.toString(16) +
                  ' geom 0x' + bgeom.toString(16)); } catch (e) { }
        if (bvt !== 0x77c124 || !bgeom) {
          pushLine('p2 build: not a ZLNKOBJ with a geom (vt 0x' + bvt.toString(16) + ') -- stopping');
          return;
        }
        var bg = ptr(bgeom);
        /* 1. the mesh, 2. the animation metadata -- both BEFORE ClassInit */
        bg.add(0x68).writeU32(bPrim);
        /* ⚠ THE ANIMATION COLLECTION MUST MATCH THE SKELETON. Lending the tengu template's
           collection gave a 48-bone database to a 57-bone ninja skeleton, and
           ActivatePoseAnim("Std_Pose") returned null -- nothing in that collection fits.
           The PLAYER is the right source: it carries a bone modifier at +0x9c, so ZFFPlayer
           descends from ZLNKOBJ and its +0x88 is the NINJA collection, which is what prim 4779's
           skeleton was built for. Fall back to the template only if there is no player. */
        var bSrc = bT, bSrcWhat = 'the template body';
        var bPg = tlU32(0x86382c, 0), bPl = bPg ? tlU32(bPg, 0xa2c) >>> 0 : 0;
        if (bPl && (tlU32(ptr(bPl), 0x9c) >>> 0)) {
          bSrc = ptr(bPl);
          bSrcWhat = 'the live player (ninja collection)';
        }
        var bAc = tlU32(bSrc, 0x88) >>> 0, bTn = tlU32(bSrc, 0x94) >>> 0;
        if (bAc) body.add(0x88).writeU32(bAc);
        if (bTn) body.add(0x94).writeU32(bTn);
        try { log('p2 build: anim collection 0x' + bAc.toString(16) + ' from ' + bSrcWhat); }
        catch (e) { }
        body.add(0x4c).writeU32(tlU32(bT, 0x4c) >>> 0);          // m_lVariantId
        /* THE TAG THE ENGINE ASSERTS ON. At 0x45b1f8 it demands `byte[obj+0x0e] == 5` right after
           the predicate below; the diff had already shown +0x0c as 0x00050000 on a real body and 0
           on ours, and I dismissed it as "a flags field". Copy the whole dword, tag included. */
        body.add(0x0c).writeU32(tlU32(bT, 0x0c) >>> 0);
        /* 3. the skeleton */
        var bFn = ptr(bvt).add(62 * 4).readPointer();
        new NativeFunction(bFn, 'void', ['pointer'], 'thiscall')(body);
        var bBone = tlU32(body, 0x9c) >>> 0;
        try { log('p2 build: ClassInit done, bone 0x' + bBone.toString(16)); } catch (e) { }
        /* 4. the geom's render state, from a real body, and a position -- same tick */
        [0x3c, 0x40, 0x44, 0x48, 0x4c, 0x54].forEach(function (o) {
          bg.add(o).writeU32(tlU32(bTG, o) >>> 0);
        });
        /* ⚠ WRITE THE MODEL AGAIN, AFTER ClassInit. Measured: the build logged prim 5091 and the
           finished clone carried 4523, and nothing here copies a prim (the template copy above is
           only 0x3c..0x54) -- so the pre-ClassInit write does not survive slot 62. It still has to
           happen before ClassInit, because the bone count is sized from it; writing it a second
           time afterwards leaves the bones right AND the model right. Without this the ninja sync
           rebuilt forever: the clone's prim never became the player's, so the next frame asked for
           another rebuild, every ~620ms. */
        bg.add(0x68).writeU32(bPrim);
        var bGot = tlU32(bg, 0x68) >>> 0;
        try {
          log('p2 build: prim after ClassInit = ' + bGot +
              (bGot === (bPrim >>> 0) ? '' : '   <<< the write did NOT stick (wanted ' +
               bPrim + ')'));
        } catch (e) { }
        /* ⚠ CLEAR BIT 0x400 OF m_lControl. The engine's own validator (0x4fb1b0, called at
           0x45b1ee) is:
               eax = obj->+4 ; eax = geom->+0x3c ; return !((eax >> 10) & 1)
           -- it returns TRUE only while bit 0x400 is CLEAR, and asserts (int3 at 0x45b1f7) when it
           is not. Every control word we have used has it set: a fresh geom's 0x41100400, and the
           template body's 0x09038582. The PLAYER's 0x48019182 does not, which is why `p2 dyn`
           forcing the player's word was closer to right than the "fix" that removed it. */
        var bCtl = tlU32(bg, 0x3c) >>> 0;
        if (bCtl & 0x400) {
          bg.add(0x3c).writeU32((bCtl & ~0x400) >>> 0);
          try { log('p2 build: cleared m_lControl bit 0x400 (0x' + bCtl.toString(16) + ' -> 0x' +
                    ((bCtl & ~0x400) >>> 0).toString(16) + ') -- the validator demands it'); }
          catch (e) { }
        }
        /* ⚠ THE CENTRE MUST BE OUR WORLD POSITION, not the template's. Culling tests centre+radius,
           and a template body's centre holds LOCAL values -- (0, 87, 16) -- because something
           updates it from the body's transform every frame. Ours has no driver, so whatever is
           written stays: copying the template's left our body claiming to sit at the world origin
           while its mesh was 9000 units away, and it was frustum-culled before anything drew it.
           Extents and radius still come from the template; only the centre is ours. */
        /* THE CENTRE IS LOCAL. Measured against the live player: its pos (+0x24) is 0,0,0
           and its centre (+0x30) is (0.03, 58.9, -10.7) -- chest height, an offset WITHIN the
           object. The engine culls against position + centre, so writing the world position into
           both put the cull sphere at twice our coordinates and the body was frustum-culled from
           every angle. Take the local centre from the template; only +0x24 is ours. */
        var bMe = worldPlayerPos();
        for (var bc = 0; bc < 3; bc++) {
          bg.add(0x24 + bc * 4).writeFloat(bMe ? bMe[bc] : 0);
          bg.add(0x30 + bc * 4).writeU32(tlU32(bTG, 0x30 + bc * 4) >>> 0);
        }
        p2Last = { group: 'the main room (ZROOM)', gA: bg, gB: bg, mA: body, mB: body,
                   base: 0, slotA: 0, slotB: 0 };
        pushLine('p2 build: ' + body + ' (ZLNKOBJ) in ' + bRoomWhat + ' 0x' +
                 bRoom.toString(16));
        pushLine('  bones 0x' + bBone.toString(16) + '  count ' + (tlU32(body, 0x18) >>> 0) +
                 '  prim ' + bPrim + ' (' + bPrimWhy + ')  geom ' + bg);
        pushLine('  anim collection 0x' + bAc.toString(16) + ' from ' + bSrcWhat);
        pushLine('  tag +0x0e=' + body.add(0x0e).readU8() + ' (must be 5)' +
                 '  validator=' + (((tlU32(bg, 0x3c) >>> 0) & 0x400) ? 'FAILS' : 'ok'));
        pushLine('  control 0x' + (tlU32(bg, 0x3c) >>> 0).toString(16) +
                 '  draw=' + bg.add(0x58).readU16() +
                 (bMe ? ('  at ' + bMe.map(function (v) { return Math.round(v); }).join(', ')) : ''));
        pushLine('  all in one tick -- the engine never saw it half-built');
        try { log('p2 build: COMPLETE, returning to the game loop'); } catch (e) { }
      } catch (e) {
        pushLine('p2 build: threw ' + e);
        try { log('p2 build: threw ' + e); } catch (e2) { }
        try { if (ptr(0x883ffc).readU8() !== 0) ptr(0x883ffc).writeU8(0); } catch (e3) { }
      }
      return;
    }
    if (name === 'p2' && /^p2\s+mimic/i.test(cmd)) {
      /* Make our ZLNKOBJ look like one the ENGINE made, taking a live body as the template.

         Measured by diffing ours against a real tengu body (both ZLNKOBJ, 0x138 bytes): ours is
         nearly complete -- it has m_Model, m_pBoneModify, and m_pMotions2BoneCount = 57 against the
         tengu's 48, which is the right skeleton size for the ninja mesh, so ClassInit really did
         build a correct one. What differed was mostly damage I had done:

             geom +0x24  a real body's geom has NO world position (theirs is 0,0,0)
             geom +0x30  small LOCAL values, not world coordinates
             geom +0x3c  a body is 0x09038582; I had copied the PLAYER's 0x48018182
             geom +0x54  theirs 0x1226, the player's 0x2ea

         A character is positioned through its parent, not its geom -- which is why `p2 place` and
         `p2 fill` (both of which copy from the PLAYER) made it less like a real body. This copies
         the template body's control word, bounds and local centre, and puts the world position
         back to zero.

             p2 mimic            copy from the first live body the agent knows
             p2 mimic keeppos    leave our position alone (to compare) */
      var tg = [];
      try { tg = (globalThis.__mpActors ? globalThis.__mpActors(8) : []) || []; } catch (e) { }
      var tmpl = null;
      for (var ti = 0; ti < tg.length; ti++) {
        if ((tlU32(ptr(tg[ti]), 0) >>> 0) === 0x77c124) { tmpl = ptr(tg[ti]); break; }
      }
      if (!tmpl) { pushLine('p2 mimic: no live ZLNKOBJ body to copy from (load a level with one)'); return; }
      var og = p2Last && p2Last.gA ? p2Last.gA : null;
      var oo = p2Last && p2Last.mA ? p2Last.mA : null;
      if (!og || !oo) { pushLine('p2 mimic: nothing built -- `p2 spawn` first'); return; }
      var tgeom = ptr(tlU32(tmpl, 4) >>> 0);
      pushLine('p2 mimic: template body ' + tmpl + ' geom ' + tgeom);
      try {
        /* the geom's own render state, from a body rather than from the player */
        [0x3c, 0x40, 0x44, 0x48, 0x4c, 0x54].forEach(function (o) {
          og.add(o).writeU32(tlU32(tgeom, o) >>> 0);
        });
        /* local centre, and NO world position -- a real body carries neither */
        for (var c2 = 0; c2 < 3; c2++) {
          og.add(0x30 + c2 * 4).writeU32(tlU32(tgeom, 0x30 + c2 * 4) >>> 0);
          if (!/\bkeeppos\b/i.test(cmd)) og.add(0x24 + c2 * 4).writeFloat(0);
        }
        pushLine('  geom: control 0x' + (tlU32(og, 0x3c) >>> 0).toString(16) +
                 '  radius 0x' + (tlU32(og, 0x4c) >>> 0).toString(16) +
                 '  +0x54=0x' + (tlU32(og, 0x54) >>> 0).toString(16) +
                 (/\bkeeppos\b/i.test(cmd) ? '  (position kept)' : '  (position zeroed)'));
        /* the animation metadata ours never got: the collection name and template names. Shared
           with the template rather than built -- enough to test, and the strings are read-only. */
        var ac = tlU32(tmpl, 0x88) >>> 0, tn = tlU32(tmpl, 0x94) >>> 0;
        if (ac && !(tlU32(oo, 0x88) >>> 0)) {
          oo.add(0x88).writeU32(ac);
          pushLine('  animCollectionName <- 0x' + ac.toString(16) + ' (shared with the template)');
        }
        if (tn && !(tlU32(oo, 0x94) >>> 0)) {
          oo.add(0x94).writeU32(tn);
          pushLine('  m_TemplateNames    <- 0x' + tn.toString(16));
        }
        pushLine('  bones: ours ' + (tlU32(oo, 0x18) >>> 0) + ' vs template ' +
                 (tlU32(tmpl, 0x18) >>> 0) + ' (ours is the ninja mesh, so a different count is right)');
        pushLine('  then `p2 dyn` and `p2 draw`');
      } catch (e) {
        pushLine('p2 mimic: threw ' + e);
      }
      return;
    }
    if (name === 'p2' && /^p2\s+place/i.test(cmd)) {
      /* Put the body somewhere real. `p2 geom` on the ZLNKOBJ we built showed position, centre,
         extents and radius all zero -- a geom at the origin with no volume is either culled or
         fatal to draw, which is what took the process down earlier. Position first, then `p2 fill`
         (which derives the centre from +0x24), then `p2 draw`.

             p2 place            next to the player, 300 units along X
             p2 place 500        a different offset
             p2 place here       exactly on the player (useful to prove it is drawn at all) */
      var gpl = p2Last && p2Last.gA ? p2Last.gA : null;
      if (!gpl) { pushLine('p2 place: nothing built -- `p2 spawn` first'); return; }
      /* ⚠ Use worldPlayerPos(), NOT the player's geom. Its own comment says why: "+0x458 is the
         player's live world position (the base-geom route reads 0,0,0 in this build)" -- and reading
         the geom is exactly the mistake that put the first body at (300,0,0) instead of beside her. */
      var mePos = worldPlayerPos();
      if (!mePos) { pushLine('p2 place: no live player position -- load a level first'); return; }
      var off = /\bhere\b/i.test(cmd) ? 0 : 300;
      var mo = /place\s+(-?\d+(?:\.\d+)?)/i.exec(cmd);
      if (mo) off = parseFloat(mo[1]);
      try {
        var want = [mePos[0] + off, mePos[1], mePos[2]];
        for (var pi2 = 0; pi2 < 3; pi2++) {
          gpl.add(0x24 + pi2 * 4).writeFloat(want[pi2]);   // position
          gpl.add(0x30 + pi2 * 4).writeFloat(want[pi2]);   // centre, what culling reads
        }
        pushLine('p2 place: body at ' + want.map(function (v) { return Math.round(v); }).join(', ') +
                 '  (player at ' + mePos.map(function (v) { return Math.round(v); }).join(', ') + ')');
        pushLine('  now `p2 fill` for extents/radius, then `p2 draw`');
      } catch (e) {
        pushLine('p2 place: threw ' + e);
      }
      return;
    }
    if (name === 'p2' && /^p2\s+init/i.test(cmd)) {
      /* Run the ENGINE's own init virtuals on a fresh ZLNKOBJ, ONE AT A TIME, watching the field
         that decides everything (m_pBoneModify at +0x9c).

         This is the "our own setup code" layer: the sequence is ours, every step is the engine's own
         method, reached by SLOT (proven to transfer from the prototype, 415/415). From the
         prototype's ZLNKOBJ vtable (165 slots):

             62  ZLNKOBJ::ClassInit
             15  ZGEOM::DoInit
             91  ZLNKOBJ::InitObjMatBone     <- the likely bone builder
             90  ZLNKOBJ::ReinitObjMatBone
              4  ZLNKOBJ::PostLoad
             84  ZLNKOBJ::SetAttachedTo

         Stepwise on purpose: two attempts today went down because a sequence was fired at once and
         the failure landed somewhere in the middle. `p2 init` alone reports state and does nothing.  */
      var STEPS = { 62: 'ClassInit', 15: 'DoInit', 91: 'InitObjMatBone', 90: 'ReinitObjMatBone',
                    4: 'PostLoad' };
      var ob = p2Last && p2Last.mA ? p2Last.mA : null;
      if (!ob) { pushLine('p2 init: nothing built -- `p2 spawn` first'); return; }
      var ovt = tlU32(ob, 0) >>> 0;
      function initState() {
        var g = tlU32(ob, 4) >>> 0;
        return { bone: tlU32(ob, 0x9c) >>> 0, geom: g,
                 prim: g ? (tlU32(ptr(g), 0x68) >>> 0) : 0,
                 draw: g ? ptr(g).add(0x58).readU16() : 0 };
      }
      var st0 = initState();
      pushLine('p2 init: object ' + ob + ' vtable 0x' + ovt.toString(16) +
               (ovt === 0x77c124 ? ' (ZLNKOBJ)' : ovt === 0x77a50c ? ' (ZIKLNKOBJ)' : ' (NOT a link object)'));
      pushLine('  m_pBoneModify=0x' + st0.bone.toString(16) + '  geom 0x' + st0.geom.toString(16) +
               '  prim=' + st0.prim + '  draw=' + st0.draw);
      if (ovt !== 0x77c124 && ovt !== 0x77a50c) {
        pushLine('  these init virtuals belong to ZLNKOBJ -- `p2 spawn lnk` first');
        return;
      }
      /* give it the ninja mesh first: bones are sized from the prim */
      if (/\bprim\b/i.test(cmd)) {
        var gp = tlU32(ob, 4) >>> 0;
        if (!gp) { pushLine('  no geom to set a prim on'); return; }
        var pr = 4779;
        var mp2 = /prim\s+(\d+)/i.exec(cmd);
        if (mp2) pr = parseInt(mp2[1], 10);
        ptr(gp).add(0x68).writeU32(pr);
        pushLine('  prim set to ' + pr + ' (the ninja mesh is 4779)');
        return;
      }
      var ms = /\binit\s+(\d+)/i.exec(cmd);
      if (!ms) {
        pushLine('  steps, run them one at a time:');
        pushLine('    p2 init prim        give it the ninja mesh (4779) first');
        Object.keys(STEPS).forEach(function (k) {
          pushLine('    p2 init ' + k + (k.length < 2 ? '  ' : ' ') + '          ' + STEPS[k]);
        });
        pushLine('  after each one, this command re-prints m_pBoneModify.');
        return;
      }
      var slot = parseInt(ms[1], 10);
      /* ⚠ MIRROR TO THE LOG. These calls can take the process down (slot 62 on a room-parented
         object did), and the overlay dies with it -- so the evidence has to be on disk BEFORE the
         call, not printed after it. */
      try {
        log('p2 init: about to call slot ' + slot + ' (' + (STEPS[slot] || '?') + ') on ' + ob +
            ' vtable 0x' + ovt.toString(16) + '  bone=0x' + st0.bone.toString(16) +
            ' geom=0x' + st0.geom.toString(16) + ' prim=' + st0.prim +
            ' group=' + (p2Last && p2Last.group ? p2Last.group : '?'));
      } catch (e) { }
      try {
        var fn = ptr(tlU32(ob, 0) >>> 0).add(slot * 4).readPointer();
        var rng = Process.findRangeByAddress(fn);
        if (!rng || rng.protection.indexOf('x') < 0) {
          pushLine('  slot ' + slot + ' does not point at code (0x' + fn + ') -- refusing');
          return;
        }
        pushLine('  calling slot ' + slot + ' (' + (STEPS[slot] || '?') + ') at ' + fn);
        new NativeFunction(fn, 'void', ['pointer'], 'thiscall')(ob);
        try { log('p2 init: slot ' + slot + ' RETURNED -- it did not crash'); } catch (e) { }
        var st1 = initState();
        pushLine('  -> m_pBoneModify 0x' + st0.bone.toString(16) + ' -> 0x' + st1.bone.toString(16) +
                 (st1.bone && !st0.bone ? '   *** BONES CREATED ***' : ''));
        pushLine('     geom 0x' + st1.geom.toString(16) + ' prim=' + st1.prim + ' draw=' + st1.draw);
      } catch (e) {
        pushLine('  slot ' + slot + ' threw ' + e);
      }
      return;
    }
    if (name === 'p2' && /^p2\s+actor/i.test(cmd)) {
      /* The one measurement that decides the second-player route, taken from the ENGINE's own
         knowledge rather than by scanning memory for a vtable (which cannot tell a real actor from
         four coincidental bytes -- it returned props with prim 3607 and nonsense like prim 2555942).

         The agent already knows which object the remote body is: it claims it by the mesh it wears.
         So ask it, and read the fields that matter on a body the engine is really drawing:

             actor+0x9c  m_pBoneModify   (proto PDB) -- null on anything we build
             geom+0x58   the draw entry  -- non-zero means the engine is drawing it

         If a drawn character always has a bone modifier, that is the gate, and our own setup code
         has to obtain one from ZRenderBaseDll::CreateBoneModifier (vtable slot 39). */
      var acts = [];
      try { acts = (globalThis.__mpActors ? globalThis.__mpActors(8) : []) || []; } catch (e) { }
      pushLine('p2 actor: the agent knows ' + acts.length + ' body/bodies');
      if (!acts.length) {
        pushLine('  none claimed -- join a session, or load a level that has the dressed body');
      }
      for (var ai = 0; ai < acts.length; ai++) {
        var ap = ptr(acts[ai]);
        var avt = tlU32(ap, 0) >>> 0;
        var abone = tlU32(ap, 0x9c) >>> 0;
        var ag = tlU32(ap, 4) >>> 0;
        pushLine('  [' + ai + '] actor ' + ap + '  vtable 0x' + avt.toString(16) +
                 (avt === 0x78adf4 ? ' (ZFFActor)' : ''));
        pushLine('       m_pBoneModify(+0x9c) = 0x' + abone.toString(16) +
                 (abone ? '' : '   <-- NULL'));
        if (ag) {
          pushLine('       geom 0x' + ag.toString(16) + '  draw=' + ptr(ag).add(0x58).readU16() +
                   '  prim=' + (tlU32(ptr(ag), 0x68) >>> 0) +
                   '  radius=0x' + (tlU32(ptr(ag), 0x4c) >>> 0).toString(16));
        } else {
          pushLine('       no geom at +4');
        }
      }
      /* the player, for comparison: a character the engine is definitely drawing */
      try {
        var gA = tlU32(0x86382c, 0), pA = gA ? tlU32(gA, 0xa2c) : 0;
        if (pA) {
          var pg = tlU32(ptr(pA), 4) >>> 0;
          pushLine('  player  ' + ptr(pA) + '  vtable 0x' + (tlU32(ptr(pA), 0) >>> 0).toString(16) +
                   '  +0x9c=0x' + (tlU32(ptr(pA), 0x9c) >>> 0).toString(16));
          if (pg) pushLine('       geom 0x' + pg.toString(16) + '  draw=' +
                           ptr(pg).add(0x58).readU16() + '  prim=' + (tlU32(ptr(pg), 0x68) >>> 0));
        }
      } catch (e) { }
      return;
    }
    if (name === 'p2' && /^p2\s+geom/i.test(cmd)) {
      /* A geom is 0x70 bytes (FUN_00431cd0 memsets exactly that much). Lending the player's
         resource and asking for a draw entry crashed the game, so the honest next move is to see
         what a REAL character geom carries that our factory body does not, field by field, rather
         than lending one pointer at a time and finding out by crashing.

             p2 geom            our body's geom
             p2 geom player     the live player's
             p2 geom cmp        both, side by side, differences marked
             p2 geom 0x...      any geom */
      var LBL = { 0x00: 'vtable', 0x0c: 'matrix?', 0x24: 'pos.x', 0x28: 'pos.y', 0x2c: 'pos.z',
                  0x30: 'centre.x', 0x34: 'centre.y', 0x38: 'centre.z', 0x3c: 'm_lControl',
                  0x4c: 'radius', 0x54: '-', 0x58: 'DRAW ENTRY', 0x5c: '-', 0x60: 'RESOURCE',
                  0x64: 'dynId', 0x68: 'PrimId', 0x6c: '-' };
      function geomOfPlayer() {
        var g1 = tlU32(0x86382c, 0), p1 = g1 ? tlU32(g1, 0xa2c) : 0;
        return p1 ? ptr(tlU32(ptr(p1), 4) >>> 0) : null;
      }
      function dumpGeom(g, label) {
        pushLine(label + ' ' + g + ':');
        for (var o = 0; o < 0x70; o += 4) {
          var v = tlU32(g, o) >>> 0;
          if (!v && !LBL[o]) continue;                    // skip the quiet zeroes
          pushLine('  +0x' + ('0' + o.toString(16)).slice(-2) + '  0x' +
                   ('00000000' + v.toString(16)).slice(-8) +
                   (LBL[o] ? '   ' + LBL[o] : ''));
        }
      }
      var mgG = /0x([0-9a-f]{5,})/i.exec(cmd);
      if (/\bcmp\b/i.test(cmd)) {
        var pg = geomOfPlayer();
        var og = p2Last && p2Last.gA ? p2Last.gA : null;
        if (!pg) { pushLine('p2 geom cmp: no live player'); return; }
        if (!og) { pushLine('p2 geom cmp: no body yet -- `p2 spawn` first'); return; }
        pushLine('p2 geom cmp: player ' + pg + '  vs  our body ' + og);
        pushLine('  off     player     ours       ');
        for (var o2 = 0; o2 < 0x70; o2 += 4) {
          var a2 = tlU32(pg, o2) >>> 0, b2 = tlU32(og, o2) >>> 0;
          if (a2 === 0 && b2 === 0) continue;
          pushLine('  +0x' + ('0' + o2.toString(16)).slice(-2) + '  0x' +
                   ('00000000' + a2.toString(16)).slice(-8) + '  0x' +
                   ('00000000' + b2.toString(16)).slice(-8) +
                   (a2 !== b2 ? '  <<' : '  ==') + (LBL[o2] ? '  ' + LBL[o2] : ''));
        }
        pushLine('  `<<` = differs. Those are what the renderer would miss on ours.');
        return;
      }
      var gg = mgG ? ptr(parseInt(mgG[1], 16))
                   : (/\bplayer\b/i.test(cmd) ? geomOfPlayer()
                                              : (p2Last && p2Last.gA ? p2Last.gA : null));
      if (!gg) { pushLine('p2 geom: nothing to dump (`p2 spawn` first, or give 0x...)'); return; }
      dumpGeom(gg, /\bplayer\b/i.test(cmd) ? 'player geom' : 'geom');
      return;
    }
    if (name === 'p2' && /^p2\s+gate/i.test(cmd)) {
      /* Read, and on request clear, the allocator's re-entrancy flag -- the recovery for a session
         where an assert left it set. Only ever 0 or 1 in normal running. */
      var gv = -1; try { gv = ptr(0x883ffc).readU8(); } catch (e) { }
      pushLine('allocator gate [0x883ffc] = ' + gv);
      if (/\bclear\b/i.test(cmd)) {
        try { ptr(0x883ffc).writeU8(0); pushLine('  cleared'); } catch (e) { pushLine('  ' + e); }
      } else if (gv !== 0) {
        pushLine('  stuck from an aborted allocation -- `p2 gate clear` to recover');
      }
      return;
    }
    if (name === 'p2' && /^p2\s+clone/i.test(cmd)) {
      /* LET THE ENGINE MAKE IT. slot 79 = ZGEOM::DuplicateInit(group, pos, dir, name, bool),
         the call that produced this project's only visible runtime duplicate. Same slot on
         ZFFPlayer as on ZSTDOBJ, verified against the prototype's vtables. */
      try {
        var gga = tlU32(0x86382c, 0), pla = gga ? tlU32(gga, 0xa2c) : 0;
        if (!pla) { pushLine('p2 clone: no live player -- load a level first'); return; }
        var src = ptr(pla);
        /* `p2 clone body` duplicates the remote-player body instead: an engine-made character
           that is already in the world and already rendering. If that duplicates and the player
           does not, the difference is the player rather than the mechanism. */
        if (/\bbody\b/i.test(cmd)) {
          var acts = [];
          try { acts = (globalThis.__mpActors ? globalThis.__mpActors(3) : []) || []; }
          catch (e) { }
          if (!acts.length) { pushLine('p2 clone body: no body found (join a session first)'); return; }
          src = ptr(acts[0]);
          pushLine('p2 clone: source = the remote-player body ' + src);
        }
        var pp = src, pbg2 = ptr(tlU32(pp, 4));
        /* FACTORY_GLOBAL. ZGEOM::Duplicate -> the factory at 0x4fcad0, whose FIRST instruction is
               cmp dword ptr [0x883ff8], 0 ; jne ok ; int3
           so a null here asserts before anything else happens. */
        /* WHICH assert? "breakpoint triggered" tells us an int3 fired but not where, and the
           chain is Duplicate -> virtual -> factory -> allocator. An exception handler sees the
           faulting PC, which turns a dead end into a Ghidra address. Installed once. */
        if (!globalThis.__p2ExcOn) {
          globalThis.__p2ExcOn = 1;
          try {
            Process.setExceptionHandler(function (det) {
              try {
                var pc = det.context.pc;
                var m = Process.findModuleByAddress(pc);
                log('p2: ' + det.type + ' at ' + pc +
                    (m ? (' = ' + m.name + '+0x' + pc.sub(m.base).toUInt32().toString(16)) : ''));
              } catch (e) { }
              return false;          // let frida report it as usual
            });
          } catch (e) { }
        }
        var fac = tlU32(0x883ff8, 0) >>> 0;
        pushLine('p2 clone: factory global [0x883ff8] = 0x' + fac.toString(16) +
                 (fac ? '' : '  <-- NULL, the factory will assert'));
        if (!fac) { pushLine('  nothing can be duplicated until that is set (is a level loaded?)'); return; }
        /* THE ALLOCATOR'S TWO GUARDS, read from 0x45c4e0:
               mov cl, byte [ecx+0x28]        ecx = the factory object
               cmp cl, bl / int3              <- [factory+0x28] must be 0  (a LOCK byte)
               cmp byte [0x883ffc], bl / int3 <- the global must be 0      (re-entrancy flag)
               ...
               mov byte [0x883ffc], 1         <- and it SETS that flag, which is why a failed
                                                 attempt leaves it at 1 and poisons the next one.
           `p2 clone open` clears both for the duration of the call and restores them, including
           after a throw. */
        /* ⚠ RESTORED: my own edit spliced these away, which is why the last run died on
           "'room' is not defined" before it ever reached the engine. */
        var src = ptr(pla);
        if (cmd.toLowerCase().indexOf('body') >= 0) {
          var acts9 = [];
          try { acts9 = (globalThis.__mpActors ? globalThis.__mpActors(3) : []) || []; }
          catch (e) { }
          /* No session? Any engine-made ACTOR answers the question just as well -- the point is
             actor-vs-player, not which actor. The level hands us its actors as it builds
             (mpBorn), so fall back to those before giving up. */
          if (!acts9.length && mpBorn && mpBorn.length) {
            acts9 = mpBorn.filter(function (z) {
              try { return (worldU32(ptr(z), 0) >>> 0) === 0x78adf4; } catch (e) { return false; }
            });
            if (acts9.length) {
              pushLine('p2 clone: no session -- using an actor the level built (' +
                       acts9.length + ' live)');
            }
          }
          /* ⚠ A REAL ZFFActor, not whatever is first. The list handed back a ZLNKOBJ -- a link
             object that hangs off another object and is not room-chained at all (its own geom
             reads room=0) -- so the "actors can be duplicated" test was never testing an actor.
             Filter by the actor vtable, and say what was rejected. */
          var actorsOnly = acts9.filter(function (z) {
            try { return (worldU32(ptr(z), 0) >>> 0) === 0x78adf4; } catch (e) { return false; }
          });
          if (!actorsOnly.length && mpBorn && mpBorn.length) {
            actorsOnly = mpBorn.filter(function (z) {
              try { return (worldU32(ptr(z), 0) >>> 0) === 0x78adf4; } catch (e) { return false; }
            });
          }
          if (!actorsOnly.length) {
            pushLine('p2 clone body: no ZFFActor among ' + acts9.length + ' candidate(s) -- ' +
                     'they are link objects, not actors');
            return;
          }
          pushLine('p2 clone: ' + actorsOnly.length + ' real ZFFActor(s) to choose from');
          src = ptr(actorsOnly[0]);
          pushLine('p2 clone: source = the remote-player body ' + src);
        }
        var pp = src, pbg2 = ptr(tlU32(pp, 4));
        var gq = tlU32(0x863810, 0), pq = gq ? tlU32(gq, 0xa8) : 0;
        var room = pq ? tlU32(pq, 0x98) : 0;
        if (!room) { pushLine('p2 clone: no main room'); return; }
        pushLine('p2 clone: source ' + pp + ' geom ' + pbg2 + ' room 0x' + room.toString(16));
        var lockAt = ptr(fac).add(0x28);
        var lock0 = lockAt.readU8();
        var gate0 = ptr(0x883ffc).readU8();
        var wantOpen = cmd.toLowerCase().indexOf('open') >= 0;
        pushLine('p2 clone: guards -- factory+0x28 = ' + lock0 + ', [0x883ffc] = ' + gate0 +
                 ((lock0 || gate0) ? '   (non-zero asserts)' : ''));
        var opened = false;
        if ((lock0 || gate0) && wantOpen) {
          try { lockAt.writeU8(0); ptr(0x883ffc).writeU8(0); opened = true;
                pushLine('p2 clone: both guards cleared for this call'); } catch (e) { }
        } else if (lock0 || gate0) {
          pushLine('  `p2 clone open` clears them for the call and puts them back');
          return;
        }
        function restoreGuards() {
          try { lockAt.writeU8(lock0); ptr(0x883ffc).writeU8(gate0); } catch (e) { }
        }

        var here = worldPlayerPos() || [0, 0, 0];
        var posB = Memory.alloc(12), dirB = Memory.alloc(12);
        p2Keep.push(posB, dirB);
        posB.writeFloat(here[0] + 150); posB.add(4).writeFloat(here[1]);
        posB.add(8).writeFloat(here[2]);
        dirB.writeFloat(0); dirB.add(4).writeFloat(0); dirB.add(8).writeFloat(1);
        var nm2 = Memory.allocUtf8String('P2Clone');
        p2Keep.push(nm2);

        var dup = new NativeFunction(ptr(tlU32(pp, 0)).add(79 * 4).readPointer(), 'pointer',
                                     ['pointer', 'pointer', 'pointer', 'pointer', 'pointer',
                                      'int'], 'thiscall');
        var out = null;
        try { out = dup(pp, ptr(room), posB, dirB, nm2, 1); }
        catch (e) {
          if (opened) restoreGuards();
          pushLine('p2 clone: DuplicateInit threw ' + e);
          return;
        }
        if (opened) restoreGuards();
        if (!out || out.isNull()) { pushLine('p2 clone: DuplicateInit returned null'); return; }
        var cbg = tlU32(out, 4) >>> 0;
        pushLine('p2 clone: -> ' + out + '  vtable 0x' + tlU32(out, 0).toString(16) +
                 '  geom 0x' + cbg.toString(16));
        if (cbg) {
          var cb = ptr(cbg);
          pushLine('p2 clone: geom prim=' + (tlU32(cb, 0x68) >>> 0) +
                   ' draw=' + cb.add(0x58).readU16() +
                   ' room=' + cb.add(0x5a).readU16() +
                   ' ctrl=0x' + (tlU32(cb, 0x3c) >>> 0).toString(16));
          p2Last = { gA: cb, gB: cb, mA: out, mB: out, base: 0, slotA: 0, slotB: 0 };
          /* FINISH IT, IN ORDER. The clone comes back with room=0 -- in no room at all -- and
             the draw chain is built from the engine's SPATIAL structures, so membership is what
             makes a thing visible. Put it where we want it, put it in the room, then register it
             in the dynamic quadtree (the sequence that made the duplicate table visible).
             ⚠ ZROOM::AttachGeom is slot 93 and takes (geom, BOOL) -- the missing bool is what
             made an earlier attempt look like a no-op. */
          try {
            var pz = worldPlayerPos();
            if (pz) {
              cb.add(0x24).writeFloat(pz[0] + 150);
              cb.add(0x28).writeFloat(pz[1]);
              cb.add(0x2c).writeFloat(pz[2]);
              pushLine('p2 clone: placed at ' + Math.round(pz[0] + 150) + ',' +
                       Math.round(pz[1]) + ',' + Math.round(pz[2]));
            }
          } catch (e) { pushLine('p2 clone: could not place it: ' + e); }
          /* WHAT did we actually clone? The RTTI name answers whether this is the ninja actor
             or some prop that happened to be first in the list -- prim 3005 looks like a prop. */
          try {
            pushLine('p2 clone: source class = ' + (worldRtti(tlU32(pp, 0) >>> 0) || '?') +
                     ', clone class = ' + (worldRtti(tlU32(out, 0) >>> 0) || '?'));
          } catch (e) { }
          /* ROOM MEMBERSHIP, copied from the source. AttachGeom left room=0 (it early-returns
             when the geom's group already matches, and walks [geom+0x50], which is empty on a
             fresh clone). The source geom IS in a room and is drawn, so take its room index and
             list fields -- membership is what the draw chain is built from. */
          try {
            var sbg = pbg2;
            cb.add(0x5a).writeU16(sbg.add(0x5a).readU16());          // room index
            cb.add(0x54).writeU32(tlU32(sbg, 0x54) >>> 0);           // list id / light flags
            if ((tlU32(cb, 0x50) >>> 0) === 0) cb.add(0x50).writeU32(tlU32(sbg, 0x50) >>> 0);
            pushLine('p2 clone: copied room membership from the source -- room=' +
                     cb.add(0x5a).readU16() + ' (source room=' + sbg.add(0x5a).readU16() + ')');
          } catch (e) { pushLine('p2 clone: copying membership threw ' + e); }
          try {
            var rmA = tlU32(0x863810, 0), pA = rmA ? tlU32(rmA, 0xa8) : 0;
            var mrA = pA ? tlU32(pA, 0x98) : 0;
            if (mrA) {
              new NativeFunction(ptr(tlU32(ptr(mrA), 0)).add(93 * 4).readPointer(), 'void',
                                 ['pointer', 'pointer', 'int'], 'thiscall')(ptr(mrA), cb, 1);
              pushLine('p2 clone: AttachGeom(room, clone, true) -> room=' +
                       cb.add(0x5a).readU16() + ' draw=' + cb.add(0x58).readU16());
            }
          } catch (e) { pushLine('p2 clone: AttachGeom threw ' + e); }

          try {
            var gb2 = tlU32(0x863810, 0), pb2 = gb2 ? tlU32(gb2, 0xa8) : 0;
            var rm2 = pb2 ? tlU32(pb2, 0x98) : 0;
            if (rm2) {
              var mr2 = ptr(rm2);
              if ((tlU32(cb, 0x3c) & 0xff) === 0) {
                cb.add(0x3c).writeU32((tlU32(cb, 0x3c) | 1) >>> 0);
              }
              if (mr2.add(0x69).readU8()) {
                var rr = new NativeFunction(ptr(0x510f10), 'pointer', ['pointer', 'pointer'],
                                            'thiscall')(mr2, cb);
                pushLine('p2 clone: AddDynamicGeom -> ' + rr + '  draw=' + cb.add(0x58).readU16());
              } else {
                pushLine('p2 clone: the room has no dynamic container -- run `p2 dyn`');
              }
            }
          } catch (e) { pushLine('p2 clone: dynamic registration threw ' + e); }
        }
        pushLine('  look 150 units east of yourself');
      } catch (e) { pushLine('p2 clone: threw ' + e); }
      return;
    }
    if (name === 'p2' && /^p2\s+dyn/i.test(cmd)) {
      /* THE DYNAMIC QUADTREE -- the path that has actually produced a visible runtime geom here
         before (Tools/dyn_collision2.py, the two-tables mod). Ghidra ruled out the room-chain
         route: the geom call in the attach path has four callers and NONE of them runs during a
         level load, because static geometry is not drawn from that chain. */
      if (!p2Last) { pushLine('p2 dyn: run `p2` first'); return; }
      try {
        var g8 = tlU32(0x863810, 0), p18 = g8 ? tlU32(g8, 0xa8) : 0;
        var mainRoom = p18 ? tlU32(p18, 0x98) : 0;
        if (!mainRoom) { pushLine('p2 dyn: no main room (is a level loaded?)'); return; }
        var mr = ptr(mainRoom);
        pushLine('p2 dyn: main room ' + mr + ' vtable 0x' + tlU32(mr, 0).toString(16) +
                 ' (want 0x777e14)');
        /* P2_DYN_LOOKS_FIRST. room+0x69 is the container flag dyn_collision2 zeroes before
           building one. That script was written for C01, where there is none; a level that
           already has dynamic objects HAS one, and tearing it down then rebuilding it is what
           asserted ("breakpoint triggered" is an int3, i.e. an engine assert -- the call at the
           neighbouring address worked fine). So: read it, and only build when it is empty. */
        var hadContainer = mr.add(0x69).readU8();
        var force = /force/i.test(cmd);
        pushLine('p2 dyn: room[0x69] = ' + hadContainer +
                 (hadContainer ? ' (a dynamic container already exists)' : ' (none yet)'));
        if (!hadContainer || force) {
          try {
            if (force) mr.add(0x69).writeU8(0);
            new NativeFunction(ptr(0x510da0), 'void', ['pointer', 'int'], 'thiscall')(mr, 1);
            pushLine('p2 dyn: MakeDynamicContainer ok, room[0x69]=' + mr.add(0x69).readU8());
          } catch (e) { pushLine('p2 dyn: MakeDynamicContainer threw ' + e); }
          try {
            new NativeFunction(ptr(0x5125b0), 'void', ['pointer'], 'thiscall')(mr);
            pushLine('p2 dyn: CreateDynamicTrees ok');
          } catch (e) { pushLine('p2 dyn: CreateDynamicTrees threw ' + e); }
        } else {
          pushLine('p2 dyn: leaving the existing container alone (`p2 dyn force` rebuilds it)');
        }
        /* ⚠ THE ASSERT IS ON THE LOW BYTE. AddDynamicGeom (0x510f10) opens with two int3 guards:
               cmp byte ptr [room + 0x69], 0   -- the room needs a dynamic container
               cmp byte ptr [geom + 0x3c], 0   -- and the geom needs a non-zero CONTROL BYTE
           dyn_collision2 tests the whole u32 and writes 1 when it is zero, which was enough for
           its clone. Ours reads 0x3100000 -- non-zero as a word, zero in the byte the engine
           actually looks at -- so the guard skipped it and the engine asserted. Take the live
           player's control word, which is by definition one the engine accepts, and make sure the
           low byte is set. */
        var plg = null;
        try {
          var gg9 = tlU32(0x86382c, 0), pl9 = gg9 ? tlU32(gg9, 0xa2c) : 0;
          if (pl9) plg = ptr(tlU32(ptr(pl9), 4));
        } catch (e) { }
        var mine = tlU32(p2Last.gB, 0x3c) >>> 0;
        var theirs = plg ? (tlU32(plg, 0x3c) >>> 0) : 0;
        var want = theirs || mine;
        if ((want & 0xff) === 0) want = (want | 1) >>> 0;
        p2Last.gB.add(0x3c).writeU32(want);
        pushLine('p2 dyn: control 0x' + mine.toString(16) + ' -> 0x' + want.toString(16) +
                 '  (the live player geom has 0x' + theirs.toString(16) +
                 '; the engine asserts on the LOW BYTE)');
        try {
          var r8 = new NativeFunction(ptr(0x510f10), 'pointer', ['pointer', 'pointer'],
                                      'thiscall')(mr, p2Last.gB);
          pushLine('p2 dyn: AddDynamicGeom -> ' + r8 +
                   '  draw=' + p2Last.gB.add(0x58).readU16() +
                   ' dynId=0x' + (tlU32(p2Last.gB, 0x64) >>> 0).toString(16));
          pushLine('  look 150 units east of yourself');
        } catch (e) { pushLine('p2 dyn: AddDynamicGeom threw ' + e); }
      } catch (e) { pushLine('p2 dyn: threw ' + e); }
      return;
    }
    if (name === 'p2' && /^p2\s+ctrl/i.test(cmd)) {
      /* THE CONTROL FLAGS. `p2`'s makeGeom() zeroes m_lControl (+0x3c) -- and
         ZBaseGeom::SetControl is one of the four callers of AttachToRoomsDrawLists, so a geom
         whose control word says nothing may simply never be asked to draw. Copy the live
         player's, then try the attach again. Field writes only: SetControl itself is non-virtual
         and we have no retail address for it. */
      if (!p2Last) { pushLine('p2 ctrl: run `p2` first'); return; }
      try {
        var gg7 = tlU32(0x86382c, 0), pl7 = gg7 ? tlU32(gg7, 0xa2c) : 0;
        if (!pl7) { pushLine('p2 ctrl: no live player'); return; }
        var pbg7 = ptr(tlU32(ptr(pl7), 4));
        var was = tlU32(p2Last.gB, 0x3c) >>> 0, want = tlU32(pbg7, 0x3c) >>> 0;
        p2Last.gB.add(0x3c).writeU32(want);
        p2Last.gA.add(0x3c).writeU32(want);
        pushLine('p2 ctrl: m_lControl 0x' + was.toString(16) + ' -> 0x' + want.toString(16) +
                 ' (copied from the live player geom ' + pbg7 + ')');
        pushLine('  now run `p2 attach` again');
      } catch (e) { pushLine('p2 ctrl: threw ' + e); }
      return;
    }
    if (name === 'p2' && /^p2\s+attach/i.test(cmd)) {
      /* THE DRAW ENTRY, the one thing the second player still lacks.

         `ZBaseGeom::AttachToRoomsDrawLists(ZROOM*)` is the right function and is NOT virtual
         (proto rva 0xe67c8), so it cannot be called by slot. `ZROOM::AttachGeom` is virtual --
         slot 93, and ZROOM's table is 139 slots in BOTH builds -- and the earlier crash with it
         is explained: that geom came from NewOp(112), outside the pool, with no index. This one
         is a real pool slot spliced into the room chain. */
      if (!p2Last) { pushLine('p2 attach: run `p2` first'); return; }
      /* ===== `p2 attach fresh` -- THE STEP THAT MAKES THE BODY VISIBLE =====
         ZROOM::AttachGeom (slot 93, 0x50bcf0) wraps the worker 0x4fd270, which opens
             mov ecx, esi ; call 0x42f120 (GetRoom) ; cmp eax, edi ; je <return>
         so it does NOTHING when the geom's room already IS this room -- and it always is, because
         CreateGeom made the geom in that room. GetRoom is just
             eax = [geom+0x50]; if (!eax) return 0; return *(eax+0x60)
         and within the worker [esi+0x50] is READ EXACTLY ONCE (the cmp that skips the detach
         branch) and never dereferenced -- so nulling m_pParent across the call is safe and lets
         the whole body run, including the room DRAW-LIST splice. Being in a room
         (m_iDynamicParentNr) and being in its DRAW LIST are different things; ZROOM +0x120 is
         m_lDynamicGeomsDrawList. Confirmed at the GPU: 66 -> 79 draw calls per frame. */
      if (p2Has(cmd, 'fresh')) {
        try {
          /* ⚠ THE MAIN ROOM, NOT THE PLAYER'S. The body is BUILT in the player's room, but
             the working attach targeted the MAIN room (gameData+0xa8 -> +0x98) -- and that
             asymmetry is load-bearing: attaching to the main room splices the geom into the
             list the renderer walks (link 0x10fa -> 0x2824, parent SET BY THE ATTACH),
             while targeting the player's room gives a self-referential link (0x2a992a99) --
             a list of one -- and the body stays invisible. Rebuilding this from the doc I
             'tidied' it to the player's room and lost the behaviour. */
          var roomF = p2MainRoom();
          if (!roomF || (tlU32(ptr(roomF), 0) >>> 0) !== 0x777e14) {
            pushLine('p2 attach fresh: no ZROOM'); return;
          }
          var gbF = p2Last.gB;
          var oldP = tlU32(gbF, 0x50) >>> 0;
          pushLine('p2 attach fresh: parent 0x' + oldP.toString(16) + '  before: draw=' +
                   gbF.add(0x58).readU16() + ' dynParent=' + gbF.add(0x5a).readU16());
          gbF.add(0x50).writeU32(0);
          try {
            new NativeFunction(ptr(tlU32(ptr(roomF), 0) >>> 0).add(93 * 4).readPointer(),
                               'void', ['pointer', 'pointer', 'int'], 'thiscall')(
              ptr(roomF), gbF, 1);
          } catch (eA) { pushLine('  AttachGeom threw ' + eA); }
          var nowP = tlU32(gbF, 0x50) >>> 0;
          if (!nowP && oldP) { gbF.add(0x50).writeU32(oldP); pushLine('  parent restored'); }
          else { pushLine('  parent now 0x' + nowP.toString(16) +
                          (nowP === oldP ? '' : ' -- SET BY THE ATTACH')); }
          pushLine('  after:  draw=' + gbF.add(0x58).readU16() + ' dynParent=' +
                   gbF.add(0x5a).readU16() + ' link=0x' + (tlU32(gbF, 0x5c) >>> 0).toString(16));
        } catch (eB) { pushLine('p2 attach fresh: ' + eB); }
        return;
      }
      try {
        var g6 = tlU32(0x863810, 0), p16 = g6 ? tlU32(g6, 0xa8) : 0;
        var room6 = p16 ? tlU32(p16, 0x98) : 0;
        if (!room6) { pushLine('p2 attach: no room found (is a level loaded?)'); return; }
        var rp6 = ptr(room6);
        pushLine('p2 attach: room ' + rp6 + ' vtable 0x' + tlU32(rp6, 0).toString(16));
        /* ATTACH_WITH_THE_BOOL. Both overloads take (geom, bool) and the first attempt passed
           no bool at all, so the engine read the stack. Slot 92 is the ZGEOM* overload, shared
           with ZGROUP -- and ZGROUP::AttachGeom is one of only four callers of
           ZBaseGeom::AttachToRoomsDrawLists, which is the function that hands out a draw entry. */
        var before = p2Last.gB.add(0x58).readU16();
        var rvt = ptr(tlU32(rp6, 0));
        var after = before;
        [[92, 'AttachGeom(ZGEOM*, true) [the ZGROUP implementation]'],
         [93, 'AttachGeom(ZBaseGeom*, true) [ZROOM\'s override]']].forEach(function (step) {
          if (after) return;                       // already has one: stop poking the engine
          try {
            var fn = new NativeFunction(rvt.add(step[0] * 4).readPointer(), 'void',
                                        ['pointer', 'pointer', 'int'], 'thiscall');
            fn(rp6, p2Last.gB, 1);
            after = p2Last.gB.add(0x58).readU16();
            pushLine('p2 attach: slot ' + step[0] + ' ' + step[1] + ' -> draw ' + after);
          } catch (e) {
            pushLine('p2 attach: slot ' + step[0] + ' threw ' + e);
          }
        });
        pushLine('p2 attach: draw entry ' + before + ' -> ' + after +
                 '  room=' + p2Last.gB.add(0x5a).readU16() +
                 ' ctrl=0x' + (tlU32(p2Last.gB, 0x3c) >>> 0).toString(16));
        if (!after) {
          pushLine('  still 0. The remaining caller is ZBaseGeom::SetControl -- and `p2` ZEROES');
          pushLine('  m_lControl (+0x3c) when it builds the geom, so try `p2 ctrl` next');
        } else {
          pushLine('  look 150 units east of yourself');
        }
      } catch (e) {
        pushLine('p2 attach: threw ' + e);
      }
      return;
    }
    /* ⚠ THIS USED TO BE A BARE `if (name === 'p2')` CATCH-ALL, so ANY unrecognised p2 command
       ran the second-player constructor below. A typo -- `p2 hatup 78` instead of `p2 hatdup 78`
       -- silently constructed a ZFFPlayer, registered it and spliced two slots into the geom
       pool. That is a heavy, stateful operation to trigger by mistyping, and it is a candidate
       for some of today's unexplained crashes. It now needs an explicit word. */
    /* a typo should say so, not run something. Any `p2 <word>` that reached this point and is
       not one of the known subcommands gets a usage line instead of falling through. */
    if (name === 'p2' && !p2Sub(cmd, 'body') && !p2Sub(cmd, 'legacy') &&
        String(cmd).toLowerCase().trim() !== 'p2') {
      pushLine('p2: unknown subcommand -- "' + String(cmd).trim() + '"');
      pushLine('  common: go / follow / giveown / owned / sheath / seg / smooth / face / jump');
      pushLine('  hat: hatwatch (read-only) / hatshow / hatdup 78|79');
      pushLine('  diagnostics: attachlog / itemobj / itemprim / entrycmp / errs / jitter / pal');
      pushLine('  the second-player constructor is now `p2 body` (it used to run on any typo)');
      return;
    }
    if (name === 'p2' && (p2Sub(cmd, 'body') || p2Sub(cmd, 'legacy'))) {
      /* THE SECOND PLAYER, with its geoms IN THE GEOM POOL.
         Everything here was measured rather than guessed:
           * a ZFFPlayer can be constructed and registered stably -- Memory.alloc(0x111c8) + the
             real ctor 0x5dcbb0(this, name, baseGeom) + RegisterBody 0x4fa8b0 + PostLoad 0x5c4cd0
             (see Tools/spawn_second_player_test.py, 2026-07-31);
           * it was never DRAWN because its geom came from NewOp(112), which is outside the geom
             pool, and a room list chains geoms by uint16 INDEX -- a geom with no index can never be
             in a list, and a geom in no list is never drawn;
           * the pool is flat: address = base + index * 0x70, proven by the room list's prev/next
             agreeing with themselves for exactly one base out of 65536 (`geompool`).
         So: take two slots past the last live geom, build the geoms there, construct the player and
         its body on them, and splice the body's geom into the room list by index. Runs on the game
         thread, because the ctor calls engine code.
         ⚠ The pool allocator does not know these slots are taken, so the engine may hand one out
         later. This is a proof, not a shipping feature. */
      var P2 = {};
      try {
        var gg5 = tlU32(0x86382c, 0);
        var pl5 = gg5 ? tlU32(gg5, 0xa2c) : 0;
        if (!pl5) { pushLine('p2: no live player -- load a level first'); return; }
        var ppl = ptr(pl5), pbg = ptr(tlU32(ppl, 4));
        pushLine('p2: live player ' + ppl + ' geom ' + pbg);

        function sane5(bg) {
          try {
            var zg = tlU32(bg, 0x60);
            return !!zg && tlU32(ptr(zg), 4) === ptr(bg).toUInt32();
          } catch (e) { return false; }
        }
        var STR5 = 0x70, pa5 = pbg.toUInt32();
        var nx5 = pbg.add(0x5e).readU16(), pv5 = pbg.add(0x5c).readU16();
        var base5 = 0, myIdx = -1;
        for (var k5 = 0; k5 < 65536; k5++) {
          var b5 = pa5 - k5 * STR5;
          if (b5 <= 0x10000) break;
          var ok5 = true;
          if (nx5) { var nb5 = ptr(b5 + nx5 * STR5);
                     if (!sane5(nb5) || nb5.add(0x5c).readU16() !== k5) ok5 = false; }
          if (ok5 && pv5) { var pb5 = ptr(b5 + pv5 * STR5);
                            if (!sane5(pb5) || pb5.add(0x5e).readU16() !== k5) ok5 = false; }
          if (ok5) { base5 = b5; myIdx = k5; break; }
        }
        if (!base5) { pushLine('p2: could not recover the pool base'); return; }
        pushLine('p2: pool base 0x' + base5.toString(16) + ', the player is index ' + myIdx);

        var last = myIdx;
        for (var i5 = myIdx; i5 < myIdx + 6000; i5++) { if (sane5(ptr(base5 + i5 * STR5))) last = i5; }
        var slotA = last + 1, slotB = last + 2;
        var gA = ptr(base5 + slotA * STR5), gB = ptr(base5 + slotB * STR5);
        pushLine('p2: last live index ' + last + '; taking slots ' + slotA + ' and ' + slotB);

        function makeGeom(g) {
          Memory.copy(g, pbg, 0x70);              // start from the player's own geom
          g.add(0x3c).writeU32(0);                // m_lControl: unresolved, or the ctor fast-paths
          g.add(0x58).writeU16(0);                // m_lDrawEntryId
          g.add(0x5c).writeU16(0);                // m_iPrev
          g.add(0x5e).writeU16(0);                // m_iNext
          g.add(0x60).writeU32(0);                // m_pExtraGeom: the ctor writes itself here
          g.add(0x64).writeU32(0);                // m_pDynId
        }
        makeGeom(gA); makeGeom(gB);

        var RealCtor = new NativeFunction(ptr(0x5dcbb0), 'void',
                                          ['pointer', 'pointer', 'pointer'], 'thiscall');
        var RegBody = new NativeFunction(ptr(0x4fa8b0), 'uint8', ['pointer', 'pointer'], 'thiscall');
        var PostLoad = new NativeFunction(ptr(0x5c4cd0), 'uint32', ['pointer', 'uint32'], 'thiscall');

        var mA = Memory.alloc(0x111c8), mB = Memory.alloc(0x111c8);
        Memory.protect(mA, 0x111c8, 'rwx'); Memory.protect(mB, 0x111c8, 'rwx');
        var nA = Memory.allocUtf8String('P2'), nB = Memory.allocUtf8String('P2Body');
        p2Keep.push(mA, mB, nA, nB);              // frida's GC owns these; the console outlives them

        RealCtor(mA, nA, gA);
        pushLine('p2: player ctor ok, vtable 0x' + tlU32(mA, 0).toString(16) + ' (want 0x79038c)');
        RealCtor(mB, nB, gB);
        pushLine('p2: body ctor ok, vtable 0x' + tlU32(mB, 0).toString(16));
        pushLine('p2: RegisterBody -> ' + RegBody(mA, mB));
        try { PostLoad(mA, 0); PostLoad(mB, 0); pushLine('p2: PostLoad ok on both'); }
        catch (e) { pushLine('p2: PostLoad threw ' + e); }

        // where the player is standing, a couple of metres to the side
        var px = worldPlayerPos();
        if (px) {
          [gA, gB].forEach(function (g) {
            g.add(0x24).writeFloat(px[0] + 150); g.add(0x28).writeFloat(px[1]);
            g.add(0x2c).writeFloat(px[2]);
          });
        }

        /* SPLICE the body's geom into the room list, which is pure index arithmetic now:
           ours sits between the player's geom and whatever followed it.

           ⚠ P2_SPLICE_IS_UNDOABLE. Running `p2` twice in one level used to read a `next` the
           first run had already changed, and linked the geom to ITSELF -- a cycle in a list the
           renderer walks, and every measurement after it was worthless. Undo the previous splice
           first, and remember what was replaced. */
        if (p2Last && p2Last.undo) {
          try {
            var u = p2Last.undo;
            ptr(u.base + u.after * STR5).add(0x5e).writeU16(u.wasNext);
            if (u.wasNext) {
              ptr(u.base + u.wasNext * STR5).add(0x5c).writeU16(u.after);
            }
            pushLine('p2: undid the previous splice (' + u.after + ' -> ' + u.wasNext + ')');
          } catch (e) { pushLine('p2: could not undo the previous splice: ' + e); }
        }
        var oldNext = pbg.add(0x5e).readU16();
        if (oldNext === slotB) {
          pushLine('p2: the player already points at slot ' + slotB +
                   ' -- reload the level before running p2 again');
          return;
        }
        gB.add(0x5a).writeU16(pbg.add(0x5a).readU16());     // same room list
        gB.add(0x54).writeU32(tlU32(pbg, 0x54));            // same list id / light flags
        gB.add(0x5c).writeU16(myIdx);
        gB.add(0x5e).writeU16(oldNext);
        pbg.add(0x5e).writeU16(slotB);
        if (oldNext) ptr(base5 + oldNext * STR5).add(0x5c).writeU16(slotB);
        pushLine('p2: spliced slot ' + slotB + ' between ' + myIdx + ' and ' + oldNext);
        pushLine('p2: body geom now prev=' + gB.add(0x5c).readU16() + ' next=' +
                 gB.add(0x5e).readU16() + ' room=' + gB.add(0x5a).readU16() +
                 ' prim=' + tlU32(gB, 0x68) + ' draw=' + gB.add(0x58).readU16());
        pushLine('p2: look 150 units east of yourself');
        p2Keep.push(gA, gB);
        p2Last = { gA: gA, gB: gB, mA: mA, mB: mB, slotA: slotA, slotB: slotB, base: base5,
                   undo: { base: base5, after: myIdx, wasNext: oldNext } };
        pushLine('p2: `p2 attach` now tries to give it a draw entry (it has none yet)');
      } catch (e) {
        pushLine('p2: threw ' + e);
      }
      return;
    }
    if (name === 'geomdesc') {
      /* WHO owns the geom pool? `geompool` recovers the pool's base at runtime (address = base +
         index * 0x70), so whatever global holds that pointer is the pool's descriptor -- and the
         fields beside it are the count, the capacity and the free list. That is what a second
         player's body needs: a slot allocated the way the engine allocates one, rather than a
         NewOp(112) block outside the pool that can never have an index.
         The search is for the base VALUE in ninja.exe's own data, which is small and quick. */
      var gd = null;
      try {
        var g4 = tlU32(0x863810, 0);
      } catch (e) { }
      var gp4 = null;
      try {
        var gg4 = tlU32(0x86382c, 0);
        var pp4 = gg4 ? tlU32(gg4, 0xa2c) : 0;
        gp4 = pp4 ? ptr(tlU32(pp4, 4)) : null;
      } catch (e) { gp4 = null; }
      if (!gp4 || gp4.isNull()) { pushLine('geomdesc: no player geom'); return; }
      function sane4(bg) {
        try {
          var zg = tlU32(bg, 0x60);
          return !!zg && tlU32(ptr(zg), 4) === ptr(bg).toUInt32();
        } catch (e) { return false; }
      }
      var STR4 = 0x70, pa4 = gp4.toUInt32();
      var nx4 = gp4.add(0x5e).readU16(), pv4 = gp4.add(0x5c).readU16(), base4 = 0, idx4 = -1;
      for (var k4 = 0; k4 < 65536; k4++) {
        var b4 = pa4 - k4 * STR4;
        if (b4 <= 0x10000) break;
        var ok4 = true;
        if (nx4) {
          var nb4 = ptr(b4 + nx4 * STR4);
          if (!sane4(nb4) || nb4.add(0x5c).readU16() !== k4) ok4 = false;
        }
        if (ok4 && pv4) {
          var pb4 = ptr(b4 + pv4 * STR4);
          if (!sane4(pb4) || pb4.add(0x5e).readU16() !== k4) ok4 = false;
        }
        if (ok4) { base4 = b4; idx4 = k4; break; }
      }
      if (!base4) { pushLine('geomdesc: could not recover the pool base'); return; }
      pushLine('geomdesc: pool base 0x' + base4.toString(16) + ', player index ' + idx4);
      /* Look for that pointer in the module's data, and for the pool's own header just before the
         first slot (an array allocation usually carries its size in front of it). */
      /* The computed base is index 0's ADDRESS, which can sit below where the allocation really
         starts, so searching for that exact value finds nothing (it did). Look instead for any
         pointer INTO the pool held from outside it: the descriptor has to carry one. */
      var mod4 = Process.findModuleByName('ninja.exe');
      var poolLo = base4 >>> 0, poolHi = (base4 + 7200 * STR4) >>> 0;
      var found = 0, scanned4 = 0;
      Process.enumerateRanges('rw-').forEach(function (r4) {
        if (found >= 10 || scanned4 > 0x6000000) return;
        var rlo = r4.base.toUInt32(), rhi = rlo + r4.size;
        if (rhi > poolLo && rlo < poolHi) return;        // the pool itself: geoms point at geoms
        if (r4.size > 0x1000000) return;
        scanned4 += r4.size;
        var buf4 = null;
        try { buf4 = r4.base.readByteArray(r4.size & ~3); } catch (e) { return; }
        if (!buf4) return;
        var u4 = new Uint32Array(buf4);
        for (var i4 = 0; i4 < u4.length && found < 10; i4++) {
          var v4 = u4[i4] >>> 0;
          if (v4 < poolLo || v4 >= poolHi) continue;
          if ((v4 - poolLo) % STR4 !== 0) continue;      // a slot boundary, not a random pointer
          var at4 = r4.base.add(i4 * 4);
          var near = [];
          for (var o4 = -12; o4 <= 12; o4 += 4) {
            try { near.push('+' + o4 + '=0x' + tlU32(at4, o4).toString(16)); } catch (e) { }
          }
          found++;
          var inMod = (at4.compare(mod4.base) >= 0 &&
                       at4.compare(mod4.base.add(mod4.size)) < 0);
          pushLine('   pool pointer at ' + at4 + (inMod ? ' (ninja.exe+0x' +
                   at4.sub(mod4.base).toString(16) + ')' : ' (heap)') +
                   ' -> slot ' + ((v4 - poolLo) / STR4));
          pushLine('      ' + near.join(' '));
        }
      });
      if (!found) pushLine('   nothing outside the pool points at a slot boundary');
      pushLine('geomdesc: the 16 bytes before slot 0:');
      try {
        var hdr = [];
        for (var h4 = -16; h4 < 0; h4 += 4) hdr.push('0x' + tlU32(ptr(base4), h4).toString(16));
        pushLine('   ' + hdr.join(' '));
      } catch (e) { pushLine('   unreadable: ' + e); }
      return;
    }
    if (name === 'geomfree') {
      /* How big is the pool, and is there a slot a NEW body could live in?
         `geompool` proved the pool is flat (address = base + index * 0x70), so an index is pure
         arithmetic and a geom can be spliced into a room list by hand -- but only a geom that lives
         INSIDE the pool has an index at all. This walks out from the player's own slot and reports
         what each slot holds: a live geom (its wrapper points back), or something that is not a
         geom, which is a candidate home for a second player's body. */
      var gp = null;
      try {
        var g3 = tlU32(0x86382c, 0);
        var p3 = g3 ? tlU32(g3, 0xa2c) : 0;
        gp = p3 ? ptr(tlU32(p3, 4)) : null;
      } catch (e) { gp = null; }
      if (!gp || gp.isNull()) { pushLine('geomfree: no player geom'); return; }
      var STRIDE = 0x70;
      var myIdx = gp.add(0x5e).readU16() ? -1 : -1;
      // recover base the same way geompool does, but only for the stride we proved
      var pa2 = gp.toUInt32(), nx3 = gp.add(0x5e).readU16(), pv3 = gp.add(0x5c).readU16();
      function sane2(bg) {
        try {
          var zg = tlU32(bg, 0x60);
          return !!zg && tlU32(ptr(zg), 4) === ptr(bg).toUInt32();
        } catch (e) { return false; }
      }
      var base2 = 0;
      for (var k = 0; k < 65536; k++) {
        var b = pa2 - k * STRIDE;
        if (b <= 0x10000) break;
        var good = true;
        if (nx3) {
          var nb2 = ptr(b + nx3 * STRIDE);
          if (!sane2(nb2) || nb2.add(0x5c).readU16() !== k) good = false;
        }
        if (good && pv3) {
          var pb2 = ptr(b + pv3 * STRIDE);
          if (!sane2(pb2) || pb2.add(0x5e).readU16() !== k) good = false;
        }
        if (good) { base2 = b; myIdx = k; break; }
      }
      if (!base2) { pushLine('geomfree: could not recover the pool base'); return; }
      pushLine('geomfree: base 0x' + base2.toString(16) + ', the player is index ' + myIdx);
      var live = 0, dead = 0, firstFree = -1, lastLive = -1;
      var limit = Math.min(65535, myIdx + 4000);
      for (var i2 = 0; i2 <= limit; i2++) {
        var bg3 = ptr(base2 + i2 * STRIDE);
        var okg = false;
        try { okg = sane2(bg3); } catch (e) { okg = false; }
        if (okg) { live++; lastLive = i2; }
        else { dead++; if (firstFree < 0 && i2 > 8) firstFree = i2; }
      }
      pushLine('geomfree: of indices 0..' + limit + ': ' + live + ' hold a live geom, ' +
               dead + ' do not');
      pushLine('geomfree: highest live index ' + lastLive + ', first non-geom slot ' + firstFree);
      if (lastLive >= 0) {
        var after = lastLive + 1;
        var ab = ptr(base2 + after * STRIDE);
        pushLine('geomfree: the slot after the last live one (index ' + after + ' at ' + ab + ')');
        try {
          pushLine('   bytes: ' + ab.readByteArray(16) ? 'readable' : 'unreadable');
          pushLine('   backlink 0x' + tlU32(ab, 0x60).toString(16) + ' prim ' + tlU32(ab, 0x68));
        } catch (e) { pushLine('   not readable: ' + e); }
      }
      return;
    }
    if (name === 'world') {
      var ww = cmd.split(/\s+/).slice(1).map(function (x) { return x.toLowerCase(); });
      var wact = (ww[0] || '').toLowerCase();
      if (!wact || wact === 'help') {
        pushLine('world count            scan the level for static props (frame-incremental, a few seconds)');
        pushLine('world near [n]         list the n objects nearest you, marked [ON]/[off]/[kept]');
        pushLine('world left [n]         what SURVIVED a sweep: tally by class + nearest still-on');
        pushLine('world clear            switch every found prop off (keeps re-applying); protected ones stay');
        pushLine('world restore          switch them all back on');
        pushLine('world sweep [n]        switch off only the n nearest props (default 20) — good for testing');
        pushLine('world slot [n]         show/set the vtable slot used to switch props (default 21 = Activate)');
        pushLine('world empty            switch off all level content (props, actors, items, fx, grass, prompts)');
        pushLine('world protect [n]      shield the n nearest props from `world clear` (default 1)');
        pushLine('world types            scan for EVERY object (animals, villagers, plants...) by class name');
        pushLine('world hide <name>      switch off every object of one class, e.g. world hide actor');
        pushLine('world show <name>      switch that class back on');
        pushLine('world grass on|off     remove grass + tree foliage (scatter system, separate from props)');
        pushLine('world banner on|off             remove the objective/hint banner ("go to the village")');
        pushLine('world fx near <radius>          switch off ambient emitters around you');
        pushLine('world keep on|off               stop re-hiding (lets pooled effects reappear)');
        pushLine('world prompts on|off   remove the "press space" action prompt (talk/use HUD)');
        pushLine('world find <class>     locate ANY RTTI class by name, even one with no geometry');
        pushLine('world stub 0xADDR on|off   make a function return immediately (reversible)');
        pushLine('world prim <chunkid>   repoint the last spawned prop’s mesh (PrimId at bg+0x68)');
        pushLine('world probe <class>    show where a class keeps its position (bg+0x24 vs zg+0x458)');
        pushLine('world owner <class>    show the ownership chain from an object up to the player');
        return;
      }
      if (wact === 'count' || wact === 'scan') {
        worldScanStart(null); return;
      }
      if (wact === 'slot') {
        if (ww[1] === undefined) { pushLine('world: hide slot is ' + worldHideSlot + ' (21 = ZGEOM::Activate)'); return; }
        var ns = parseInt(ww[1], 10);
        if (!isFinite(ns) || ns < 0 || ns > 120) { pushLine('usage: world slot <0-120>'); return; }
        worldHideSlot = ns; pushLine('world: hide slot set to ' + ns); return;
      }
      if (wact === 'empty') {
        pushLine('world empty: scanning, then switching off all level content...');
        worldWalkStart(function () {
          var eoff = 0, ekept = 0, etally = {}, eorder = [];
          worldFailReset();
          for (var ei = 0; ei < worldFound.length; ei++) {
            var eo = worldFound[ei], elbl = worldLabel(eo);
            // Particle emitters take the scene-path test instead of the class allowlist: it is the
            // one rule proven to tell a level emitter from a pooled spell emitter, so `world empty`
            // can clear the level's smoke and fires without a separate `world fx` pass.
            if (/^ZParticleEmitter$/i.test(elbl)) {
              if (!worldIsLevelFx(eo)) { ekept++; continue; }
              if (worldSetActive(eo, false)) {
                worldHidden.push(eo); eoff++;
                if (!etally[elbl]) { etally[elbl] = 0; eorder.push(elbl); }
                etally[elbl]++;
              }
              continue;
            }
            if (!WORLD_EMPTY_CLS.test(elbl) || worldIsKeeper(eo)) { ekept++; continue; }
            // Objects belonging to a spell/projectile are attached to their owner rather than placed
            // in a room; level content sits in one. Hiding the room-less ones is what kept killing the
            // fireball -- first via ZParticleEmitter, then via its trail.
            // NOTE: worldIsLevelFx is deliberately NOT used here. It reads the scene path, which
            // separates emitter POOLS from level emitters, but ordinary props and actors do not follow
            // that layout -- applying it here kept every background prop and samurai on screen.
            // ZBackdrop is the skybox (the engine has no ZSkyObj) -- exactly one per level, and it
            // TRACKS THE CAMERA rather than sitting in a room, so the room test would always skip it.
            // It is unambiguously level content, so it is allowed past.
            if (!/^ZBackdrop$/i.test(elbl) && !worldInRoom(eo)) { ekept++; continue; }
            if (worldSetActive(eo, false)) {
              worldHidden.push(eo); eoff++;
              if (!etally[elbl]) { etally[elbl] = 0; eorder.push(elbl); }
              etally[elbl]++;
            }
          }
          worldKeepOn = true; worldKeepIdx = 0;
          eorder.sort(function (a, b) { return etally[b] - etally[a]; });
          for (var et = 0; et < eorder.length; et++) {
            pushLine('    ' + ('     ' + etally[eorder[et]]).slice(-5) + '  ' + eorder[et]);
          }
          pushLine('world empty: ' + eoff + ' object(s) off, ' + ekept + ' kept');
          worldFailReport('world empty');
          // NOT worldGrassSet(true) any more. That blanket-patches the two scatter-cluster render
          // functions (0x4a38e0 / 0x4a45d0) to `xor eax,eax; ret 4`, which stops EVERY ZScatterObj
          // drawing -- including the bush Hiro's camouflage spawns, so the spell looked broken and no
          // keeper rule could save it (the object is never consulted; the renderer just returns).
          // The sweep already hides the level's 458 scatter objects by scene path, which the author confirmed
          // is enough on its own: `world grass off` after a sweep left the grass gone and brought the
          // bush back. `world grass on` is still there if some scatter foliage survives.

          worldStubSet(0x658e10, true);                            // the "press space" action prompt
          worldStubSet(0x658f20, true);                            // the objective/hint BANNER
          pushLine('world empty: grass/foliage, skybox, action prompt and banner removed too.');
          pushLine('undo with: world restore / world prompts off / world banner off');
          pushLine('  any scatter foliage left over: world grass on (hides the camouflage bush too)');
          pushLine('  if spawned effects flash and vanish (camouflage bush, stuck arrows),');
          pushLine('  run `world keep off` — they are pooled objects being re-hidden.');
          pushLine('  level particle FX cleared too (spell/weapon FX kept, by scene path).');
        });
        return;
      }
      if (wact === 'types') {
        worldWalkStart(function () {
          var g = worldGroup(worldFound);
          for (var t = 0; t < g.order.length; t++) {
            var key = g.order[t];
            pushLine('  ' + ('     ' + g.by[key].length).slice(-5) + '  ' + key);
          }
          pushLine('`world hide <name>` switches one class off, e.g. `world hide zffactor`');
        });
        return;
      }
      if (wact === 'owner') {
        // Print each object's ownership chain (bg+0x60 = owning ZGEOM, bg+0x50 = parent base geom).
        // Hiro's holster is a ZFFItem that `world empty` keeps taking, so worldAttachedToPlayer isn't
        // reaching the player from it — this shows what the chain actually looks like.
        var oq = (ww[1] || '').trim();
        if (!oq) { pushLine('usage: world owner <class> [n]   e.g. world owner zffitem'); return; }
        if (!worldFound.length) { pushLine('run `world types` first'); return; }
        var omax = parseInt(ww[2] || '8', 10) || 8, oshown = 0, pz = worldPlayerZg();
        pushLine('player zg = 0x' + pz.toString(16));
        if (oq === 'player') {
          // Enumerate everything whose ownership chain reaches the player — i.e. Hiro's equipment.
          // If this prints nothing, the bg+0x50 chain is simply not how carried items are linked, and
          // worldAttachedToPlayer can never work; that is the thing to establish before guessing again.
          var hits = 0;
          for (var qi = 0; qi < worldFound.length; qi++) {
            var qo = worldFound[qi], qbg = qo.bg, reach = false;
            for (var qd = 0; qd < 8 && qbg && !qbg.isNull(); qd++) {
              if (worldU32(qbg, 0x60) === pz) { reach = true; break; }
              var qup = worldU32(qbg, 0x50);
              if (!qup) break;
              qbg = ptr(qup);
            }
            if (!reach) continue;
            var qp = worldPos(qo);
            pushLine('  ' + qo.zg + '  ' + worldLabel(qo) + (qp ? '  ' + qp.map(function (v) { return v.toFixed(0); }).join(', ') : '  (no pos)'));
            if (++hits >= 40) break;
          }
          pushLine('world owner player: ' + hits + ' object(s) chain to the player');
          return;
        }
        for (var oi = 0; oi < worldFound.length && oshown < omax; oi++) {
          var oo = worldFound[oi];
          if (worldLabel(oo).toLowerCase().indexOf(oq) < 0) continue;
          var chain = [], cbg = oo.bg;
          for (var od = 0; od < 8 && cbg && !cbg.isNull(); od++) {
            var own = worldU32(cbg, 0x60);
            if (!own) { chain.push('-'); break; }
            var onm = worldRtti(worldU32(ptr(own), 0)) || ('0x' + own.toString(16));
            chain.push(onm + (own === pz ? ' <<PLAYER' : ''));
            var up = worldU32(cbg, 0x50);
            if (!up) break;
            cbg = ptr(up);
          }
          var op = worldPos(oo);
          pushLine('  ' + oo.zg + (op ? '' : ' (no pos)') + '  ' + chain.join(' -> '));
          oshown++;
        }
        if (!oshown) pushLine('no objects matching "' + oq + '"');
        return;
      }
      if (wact === 'left' || wact === 'rest') {
        // What survived the sweep, nearest first, plus a tally by class — the direct answer to
        // "what is still standing and why", which `world near` alone doesn't give because it lists
        // switched-off objects too.
        if (!worldFound.length) { pushLine('run `world empty` or `world types` first'); return; }
        var lhid = worldHiddenSet(), live = [];
        for (var li = 0; li < worldFound.length; li++) {
          if (!lhid[worldFound[li].zg.toString()]) live.push(worldFound[li]);
        }
        var lg = worldGroup(live);
        pushLine('still on: ' + live.length + ' object(s) of ' + lg.order.length + ' class(es)');
        for (var lt = 0; lt < lg.order.length && lt < 14; lt++) {
          pushLine('    ' + ('     ' + lg.by[lg.order[lt]].length).slice(-5) + '  ' + lg.order[lt]);
        }
        var ln = parseInt(ww[1] || '10', 10) || 10;
        var lnear = worldNearest(live, ln);
        if (lnear.length) pushLine('  nearest still-on objects:');
        for (var lk = 0; lk < lnear.length; lk++) {
          var le = lnear[lk];
          pushLine('  ' + (worldLabel(le.o) + '                    ').slice(0, 20) +
                   ' d=' + ('      ' + le.d.toFixed(0)).slice(-6) + '  ' + le.o.zg + '  ' +
                   le.p.map(function (v) { return v.toFixed(0); }).join(', '));
        }
        return;
      }
      if (wact === 'probe') {
        // Where does a given class actually keep its world position? Statics use bg+0x24, but the
        // player's live position is at zg+0x458 — and if actors are the same, every actor position in
        // the scan is junk and `world near` can never rank them. Print both and compare.
        var pq = (ww[1] || '').trim();
        if (!pq) { pushLine('usage: world probe <class> [n]   e.g. world probe zffactor'); return; }
        if (!worldFound.length) { pushLine('run `world types` first'); return; }
        var pmax = parseInt(ww[2] || '6', 10) || 6, pshown = 0;
        var me = worldPlayerPos();
        pushLine('player: ' + (me ? me.map(function (v) { return v.toFixed(0); }).join(', ') : '(none)'));
        function f3(a) {
          for (var z = 0; z < 3; z++) if (!isFinite(a[z])) return '(bad)';
          return a.map(function (v) { return v.toFixed(0); }).join(', ');
        }
        for (var pi = 0; pi < worldFound.length && pshown < pmax; pi++) {
          var po = worldFound[pi];
          if (worldLabel(po).toLowerCase().indexOf(pq) < 0) continue;
          var a = [worldF32(po.bg, 0x24), worldF32(po.bg, 0x28), worldF32(po.bg, 0x2c)];
          var b = [worldF32(po.zg, 0x458), worldF32(po.zg, 0x45c), worldF32(po.zg, 0x460)];
          pushLine('  ' + po.zg + '  bg+24[' + f3(a) + ']  zg+458[' + f3(b) + ']');
          pshown++;
        }
        if (!pshown) pushLine('no objects matching "' + pq + '"');
        return;
      }
      if (wact === 'find') {
        var fq = (ww[1] || '').trim();
        if (!fq) { pushLine('usage: world find <class>   e.g. world find ztengutalk'); return; }
        var fvt = worldVtableByName(fq);
        if (!fvt) {
          pushLine('world find: no RTTI class matching "' + fq + '"');
          var near = [], all = worldRttiScan();
          for (var nk in all) if (nk.indexOf(fq) >= 0 || fq.indexOf(nk) >= 0) near.push(nk);
          if (near.length) pushLine('  did you mean: ' + near.slice(0, 8).join(', '));
          return;
        }
        pushLine('world find: ' + fq + ' vtable = 0x' + fvt.toString(16) + ', scanning...');
        worldScanStart(function () {
          var me = worldPlayerPos();
          for (var fi = 0; fi < worldFound.length && fi < 20; fi++) {
            var fo = worldFound[fi], fp = worldPos(fo), ds = '';
            if (fp && me) {
              var dx = fp[0] - me[0], dy = fp[1] - me[1], dz = fp[2] - me[2];
              ds = '  d=' + Math.sqrt(dx * dx + dy * dy + dz * dz).toFixed(0);
            }
            pushLine('  ' + fo.zg + ds + (fp ? '  ' + fp.map(function (v) { return v.toFixed(0); }).join(', ') : ''));
          }
        }, fvt);
        return;
      }
      if (wact === 'stub') {
        var sv2 = (ww[1] || '').trim();
        if (sv2.indexOf('0x') !== 0) { pushLine('usage: world stub 0x<function> on|off'); return; }
        var son = (ww[2] || 'on') !== 'off';
        var sva = parseInt(sv2, 16);
        if (!isFinite(sva) || sva < 0x400000) { pushLine('world stub: 0x' + sva.toString(16) + ' is not a code address'); return; }
        worldStubSet(sva, son);
        return;
      }
      if (wact === 'keep') {
        // The keep sweep re-applies the hidden set every frame because the engine re-activates props
        // as you move. But hidden objects are POOLED: when the game reuses one for a spawned effect
        // (Hiro's camouflage bush, Shun's stuck arrows, spell FX) the sweep switches it straight back
        // off, so the effect flashes and vanishes. Turning the sweep off after `world empty` leaves
        // the level clear while letting anything the engine re-activates stay visible.
        var kon = ww[1];
        if (kon !== 'on' && kon !== 'off') {
          pushLine('usage: world keep on|off');
          pushLine('  on  = keep re-hiding the hidden set every frame (default after world empty)');
          pushLine('  off = hide once and stop; reused/pooled objects become visible again');
          pushLine('  currently: ' + (worldKeepOn ? 'on' : 'off') + ', ' + worldHidden.length + ' object(s) hidden');
          return;
        }
        worldKeepOn = (kon === 'on');
        worldKeepIdx = 0;
        pushLine('world keep: ' + (worldKeepOn ? 'on — re-hiding every frame'
                                               : 'off — pooled objects can reappear when reused'));
        return;
      }
      if (wact === 'fx') {
        // Level-placed particle emitters (smoke, fireflies, waterfalls) carry a NAME in the base geom
        // at +0x6c; emitters handed out from the runtime POOL for spells do not. Hiding only the named
        // ones removes the ambient effects while leaving the pool intact, so the fireball still draws.
        // (`world hide zparticleemitter` switches off every emitter, pool included, which is what made
        // the fireball projectile invisible until impact.)
        var fon = ww[1];
        if (fon === 'near') {
          var frad = parseFloat(ww[2]) || 800;
          var fme = worldPlayerPos();
          if (!fme) { pushLine('world fx: player position unknown — load a level first'); return; }
          pushLine('world fx: hiding emitters within ' + frad + ' of you...');
          worldWalkStart(function () {
            var fo = 0;
            worldFailReset();
            for (var k = 0; k < worldFound.length; k++) {
              var o = worldFound[k];
              if (!/^ZParticleEmitter$/i.test(worldLabel(o))) continue;
              var wp = worldWorldPos(o);
              if (!wp) continue;
              var dx = wp[0] - fme[0], dy = wp[1] - fme[1], dz = wp[2] - fme[2];
              if (Math.sqrt(dx * dx + dy * dy + dz * dz) > frad) continue;
              if (!worldIsLevelFx(o)) continue;        // gameplay/spell pool, not level scenery
              if (worldSetActive(o, false)) { worldHidden.push(o); fo++; }
            }
            // deliberately NOT enabling the keep sweep: emitters are pooled, and re-hiding them
            // every frame is what makes a spell's effect flash and vanish
            pushLine('world fx: ' + fo + ' emitter(s) near you switched off  (undo: world fx off)');
            worldFailReport('world fx near');
          });
          return;
        }
        if (fon !== 'on' && fon !== 'off') {
          pushLine('usage: world fx near <radius> | world fx on|off');
          return;
        }
        if (fon === 'off') {
          var back = 0;
          for (var fi = worldHidden.length - 1; fi >= 0; fi--) {
            if (/^ZParticleEmitter$/i.test(worldLabel(worldHidden[fi]))) {
              worldSetActive(worldHidden[fi], true); worldHidden.splice(fi, 1); back++;
            }
          }
          pushLine('world fx: ' + back + ' emitter(s) back on');
          return;
        }
        pushLine('world fx: scanning for the level emitters...');
        worldWalkStart(function () {
          var fo = 0, fskip = 0;
          worldFailReset();
          for (var k = 0; k < worldFound.length; k++) {
            var o = worldFound[k];
            if (!/^ZParticleEmitter$/i.test(worldLabel(o))) continue;
            // See worldIsLevelFx: the parent chain names the zip the emitter came from.
            if (!worldIsLevelFx(o)) { fskip++; continue; } // gameplay/spell pool, not level scenery
            if (worldSetActive(o, false)) { worldHidden.push(o); fo++; }
          }
          // same reason: hide once, do not keep re-applying, or pooled emitters break spell FX
          pushLine('world fx: ' + fo + ' level emitter(s) hidden, ' + fskip + ' gameplay kept');
          pushLine('  (spell + weapon FX are matched by scene path, so they still draw)');
          pushLine('  undo: world fx off');
          if (!fo) {
            var seen = 0, nopos = 0;
            for (var q = 0; q < worldFound.length; q++) {
              if (!/^ZParticleEmitter$/i.test(worldLabel(worldFound[q]))) continue;
              seen++;
              if (!worldPos(worldFound[q])) nopos++;
            }
            pushLine('  (saw ' + seen + ' emitter(s); ' + nopos + ' had no readable position)');
          }
          pushLine('  undo with: world fx off');
          worldFailReport('world fx');
        });
        return;
      }
      if (wact === 'banner') {
        // ZMessageDisplay (vtable 0x7a15e4) draws the objective/hint BANNER -- the "go to the village"
        // nudge that appears after idling. Slot 1 = DrawBufferViewUpdate @0x658f20 (ret 8) is what puts
        // it on screen. Same shape as the `world prompts` fix, different display class.
        // ZHintAvailableDisplay (slots 0x659820 RefreshOSD / 0x6593d0 Update / 0x6591d0 draw) looks like
        // the obvious owner from its name but is NOT: stubbing all three leaves the banner up.
        // Found by mapping retail vtables from the prototype PDB -- Tools/map_vtable.py <Class>.
        var bon = ww[1];
        if (bon !== 'on' && bon !== 'off') {
          pushLine('usage: world banner on|off   (on = the objective/hint banner is removed)');
          return;
        }
        if (worldStubSet(0x658f20, bon === 'on')) {
          pushLine('world banner: ' + (bon === 'on' ? 'REMOVED' : 'back to normal'));
        }
        return;
      }
      if (wact === 'prompts') {
        // ZUseActionDisplay (vtable 0x7a15bc) is the HUD "press space to use" prompt. It is a 9-slot
        // non-ZGEOM class, so no amount of `world hide` reaches it — but slot 1 (0x658e10, ret 8) is
        // what puts the prompt up, and stubbing it removes the prompt while leaving the rest of the HUD.
        // Found by elimination with `world stub` after ZTenguTalk turned out to be the wrong system.
        var pron = ww[1];
        if (pron !== 'on' && pron !== 'off') {
          pushLine('usage: world prompts on|off   (on = the "press space" action prompt is removed)');
          return;
        }
        if (worldStubSet(0x658e10, pron === 'on')) {
          pushLine('world prompts: ' + (pron === 'on' ? 'REMOVED' : 'back to normal'));
        }
        return;
      }
      /* `world move <x> <y> <z>` -- put the last spawned clone somewhere else.
         This exists to answer one question that the whole multiplayer body rests on: does writing
         a clone's position MOVE WHAT IS DRAWN, or only its bounds? A placed static prop's geometry
         is baked in world space (measured: its base geom holds position/centre/size/radius and no
         transform), so moving one shifts culling and collision and nothing visible. A clone goes
         into the dynamic quadtree and is drawn where DuplicateInit put it -- whether it FOLLOWS a
         later write is exactly what this command shows. */
      if (wact === 'beam') {
        var bw = cmd.split(/\s+/);
        var tgt = null;
        if (bw.length >= 5) {
          tgt = [parseFloat(bw[2]), parseFloat(bw[3]), parseFloat(bw[4])];
          if (tgt.some(function (v) { return !isFinite(v); })) tgt = null;
        }
        pushLine('beam: looking for the nearest actor...');
        setTimeout(function () {
          var a = nearestActor();
          if (!a) { pushLine('beam: no actor found (is a level loaded, with enemies?)');
                    log('beam: no actor found'); return; }
          var where = tgt;
          if (!where) {
            var me2 = worldPlayerPos();
            where = me2 ? [me2[0] + 200, me2[1], me2[2] + 200] : [a.pos[0] + 250, a.pos[1], a.pos[2] + 250];
          }
          pushLine('beam: actor ' + a.zg + ' at ' + a.pos.map(function (v) { return v.toFixed(0); }).join(','));
          log('beam: nearest actor ' + a.zg + ' at ' + a.pos.map(function (v) { return v.toFixed(0); }).join(','));
          pendingBeam = { zg: a.zg, pos: where };      // the render thread does the call
        }, 30);
        return;
      }
      if (wact === 'move' || wact === 'moveprop') {
        if (!worldLastSpawnBg) { pushLine('spawn something first (e.g. `spawn table`)'); return; }
        var mw = cmd.split(/\s+/);
        var mx = parseFloat(mw[2]), my = parseFloat(mw[3]), mz = parseFloat(mw[4]);
        if (!isFinite(mx) || !isFinite(my) || !isFinite(mz)) {
          var me2 = worldPlayerPos();
          if (!me2) { pushLine('world move: usage world move <x> <y> <z>'); return; }
          mx = me2[0] + 300; my = me2[1]; mz = me2[2] + 300;   // somewhere clearly different
        }
        var was = [worldF32(worldLastSpawnBg, 0x24), worldF32(worldLastSpawnBg, 0x28),
                   worldF32(worldLastSpawnBg, 0x2c)];
        try {
          worldLastSpawnBg.add(0x24).writeFloat(mx);
          worldLastSpawnBg.add(0x28).writeFloat(my);
          worldLastSpawnBg.add(0x2c).writeFloat(mz);
        } catch (e) { pushLine('world move: ' + e); return; }
        pushLine('world move: (' + was.map(function (v) { return v.toFixed(0); }).join(',') +
                 ') -> (' + [mx, my, mz].map(function (v) { return v.toFixed(0); }).join(',') + ')');
        pushLine('  if the prop did not visibly jump, a clone is drawn where it was CREATED');
        return;
      }
      if (wact === 'prim') {
        // bg+0x68 holds a small chunk id that differs between co-located LOD siblings and points at
        // 64-byte 0x00070100 chunks carrying a bounding box — i.e. the prop's PrimId. If writing it
        // changes what the clone LOOKS like, then a custom prop needs no seed entity at all: build the
        // mesh chain in the .prm and point a runtime clone at it.
        if (!worldLastSpawnBg) { pushLine('spawn something first (e.g. `spawn hiro_table`)'); return; }
        var pv = parseInt(ww[1], 10);
        var cur = worldU32(worldLastSpawnBg, 0x68);
        if (!isFinite(pv)) { pushLine('world prim: current PrimId = ' + cur + '   (usage: world prim <chunk id>)'); return; }
        try {
          Memory.protect(worldLastSpawnBg.add(0x68), 4, 'rw-');
          worldLastSpawnBg.add(0x68).writeU32(pv);
          pushLine('world prim: ' + cur + ' -> ' + pv + ' on ' + worldLastSpawnBg + '  (look at the spawned prop)');
        } catch (e) { pushLine('world prim: ' + e); }
        return;
      }
      if (wact === 'grass') {
        var gon = ww[1];
        if (gon !== 'on' && gon !== 'off') { pushLine('usage: world grass on|off   (grass + tree foliage; on = removed)'); return; }
        if (worldGrassSet(gon === 'on')) {
          pushLine('world grass: ' + (gon === 'on' ? 'REMOVED (scatter blades sunk every frame — costs fps)' : 'back to normal'));
        }
        return;
      }
      if (wact === 'hide' || wact === 'show') {
        var q = ww.slice(1).join(' ').trim();
        if (!q) { pushLine('usage: world ' + wact + ' <class>|<0xaddress>'); return; }
        if (!worldFound.length) {
          // Having scanned first is a prerequisite, not something worth making the user remember:
          // scan, then re-enter the same command. The flag stops a fruitless scan from looping.
          if (worldAutoScan) { worldAutoScan = false; pushLine('world ' + wact + ': scan found no objects'); return; }
          worldAutoScan = true;
          pushLine('world ' + wact + ': no object list yet — scanning first...');
          worldWalkStart(function () { runCommand(cmd); });
          return;
        }
        worldAutoScan = false;
        if (q.indexOf('0x') === 0) {
          // single object by address, as printed by `world near` — lets one specific thing be
          // tested without switching off its whole class
          var tgt = null;
          for (var ai = 0; ai < worldFound.length; ai++) {
            if (worldFound[ai].zg.toString().toLowerCase() === q) { tgt = worldFound[ai]; break; }
          }
          if (!tgt) { pushLine('no object at ' + q + ' in the last scan'); return; }
          if (worldSetActive(tgt, wact === 'show')) {
            if (wact === 'hide') { worldHidden.push(tgt); worldKeepOn = true; worldKeepIdx = 0; }
            else { var one = {}; one[tgt.zg.toString()] = 1; worldUnhide(one); }
            pushLine('world ' + wact + ': ' + worldLabel(tgt) + ' at ' + q);
          } else {
            pushLine('world ' + wact + ': failed on ' + q + ' — object gone, or its class ignores slot ' + worldHideSlot);
          }
          return;
        }
        var want = (wact === 'show'), touched = 0, kept = 0, tally = {}, tOrder = [], shown = {};
        worldFailReset();
        // An exact class name wins over a substring: `world hide zffitem` must not also take
        // ZFFItemTemplate, which is a definition rather than an instance — switching those off
        // would break spawning instead of emptying the level.
        var worldExactCls = false;
        for (var x = 0; x < worldFound.length; x++) {
          if (worldLabel(worldFound[x]).toLowerCase() === q) { worldExactCls = true; break; }
        }
        for (var h = 0; h < worldFound.length; h++) {
          var ho = worldFound[h], lbl = worldLabel(ho), lc = lbl.toLowerCase();
          if (worldExactCls ? (lc !== q) : (lc.indexOf(q) < 0)) continue;
          if (!want && worldIsKeeper(ho)) { kept++; continue; }
          if (worldSetActive(ho, want)) {
            touched++;
            if (!want) worldHidden.push(ho); else shown[ho.zg.toString()] = 1;
            if (!tally[lbl]) { tally[lbl] = 0; tOrder.push(lbl); }
            tally[lbl]++;
          }
        }
        if (!want) { worldKeepOn = true; worldKeepIdx = 0; } else worldUnhide(shown);
        pushLine('world ' + wact + ': ' + touched + ' object(s)' +
                 (worldExactCls ? ' of class ' + q : ' matching "' + q + '"') +
                 (kept ? ', kept ' + kept + ' protected' : ''));
        for (var t = 0; t < tOrder.length; t++) pushLine('    ' + tally[tOrder[t]] + '  ' + tOrder[t]);
        worldFailReport('world ' + wact);
        return;
      }
      if (!worldFound.length) { pushLine('run `world count` or `world types` first'); return; }
      if (worldFoundMode !== 'all' && (wact === 'near' || wact === 'protect')) {
        pushLine('(statics-only scan — `world types` to include actors, items and the rest)');
      }
      if (wact === 'near') {
        var nn = parseInt(ww[1] || '10', 10) || 10;
        var near = worldNearest(worldFound, nn), nhid = worldHiddenSet();
        if (!near.length) { pushLine('world: no player position — load a level first'); return; }
        for (var i = 0; i < near.length; i++) {
          var e = near[i];
          pushLine('  ' + (worldLabel(e.o) + '                    ').slice(0, 20) +
                   ' d=' + ('    ' + e.d.toFixed(0)).slice(-5) + '  ' + e.o.zg + '  ' +
                   e.p.map(function (v) { return v.toFixed(0); }).join(', ') +
                   (nhid[e.o.zg.toString()] ? '  [off]' : (worldIsKeeper(e.o) ? '  [kept]' : '  [ON]')));
        }
        return;
      }
      if (wact === 'protect') {
        // Mark the nearest object(s) untouchable by `world clear`. Needed because a table spawned by the
        // external script isn't in worldProtected — this console never created it.
        var pn = parseInt(ww[1] || '1', 10) || 1;
        var keep = worldNearest(worldFound, pn);
        if (!keep.length) { pushLine('world: no player position — load a level first'); return; }
        for (var q = 0; q < keep.length; q++) worldProtected[keep[q].o.zg.toString()] = 1;
        pushLine('world: protected ' + keep.length + ' object(s) from `world clear`');
        return;
      }
      if (wact === 'clear' || wact === 'sweep') {
        var list;
        if (wact === 'sweep') {
          var sn = parseInt(ww[1] || '20', 10) || 20;
          var sn2 = worldNearest(worldFound, sn);
          if (!sn2.length) { pushLine('world: no player position — load a level first'); return; }
          list = sn2.map(function (e) { return e.o; });
        } else {
          list = worldFound;
        }
        var off = 0, skipped = 0;
        for (var k = 0; k < list.length; k++) {
          if (worldIsKeeper(list[k])) { skipped++; continue; }
          if (worldSetActive(list[k], false)) { worldHidden.push(list[k]); off++; }
        }
        worldKeepOn = true; worldKeepIdx = 0;
        pushLine('world: switched off ' + off + ' object(s)' + (skipped ? ', kept ' + skipped + ' protected' : '') +
                 ' — `world restore` to bring them back');
        return;
      }
      if (wact === 'restore') {
        worldKeepOn = false;
        var on = 0;
        for (var m = 0; m < worldHidden.length; m++) if (worldSetActive(worldHidden[m], true)) on++;
        pushLine('world: switched ' + on + ' object(s) back on');
        worldHidden = [];
        return;
      }
      pushLine('unknown: world ' + wact + '  (try `world help`)');
      return;
    }
    if (name === 'test_level' || name === 'testlevel') {
      // Runtime clone-collision path retired — it fought the engine's collision preconditions and
      // crashed. The stable approach is a file-mod stripped C01 (real house floor = real collision).
      pushLine('test_level: loading C01 (runtime box spawn disabled — using file-mod strip instead) ...');
      pendingLoad = 2; lastLoaded = 2;          // C01
      setOpen(false); return;
    }
    if (name === 'restart') {
      var cur = -1;
      try { cur = UPCOMING_LEVEL.readS32(); } catch (e) {}   // game's current/upcoming level field
      if (!(cur >= 1 && cur <= 25)) cur = (lastLoaded !== null ? lastLoaded : -1);
      if (!(cur >= 1 && cur <= 25)) { pushLine('restart: current level unknown (load a level first, or use "load <level>")'); return; }
      pushLine('restarting level ...'); pendingLoad = cur; setOpen(false); return;
    }
    if (name === 'checkpoint') {
      pushLine('restarting from last checkpoint ...'); pendingCheckpoint = true; setOpen(false); return;
    }
    if (name === 'freecam') {
      var fa = (arg || '').toLowerCase();
      var FC = dcva(0x9d53d0);   // DAT_009d53d0 = FreeCamMode flag (1=on, 0=off); also toggled by the K key
      if (fa === 'enable' || fa === 'on' || fa === '1') { try { FC.writeS32(1); pushLine('freecam ENABLED  (fly cam; K also toggles it)'); } catch (e) { pushLine('freecam err ' + e); } return; }
      if (fa === 'disable' || fa === 'off' || fa === '0') { try { FC.writeS32(0); pushLine('freecam disabled'); } catch (e) { pushLine('freecam err ' + e); } return; }
      pushLine('usage: freecam enable | freecam disable'); return;
    }
    if (name === 'help') { pushLine('commands: fov <5-170>, pov <50-5000>, camera x<n> y<n> z<n>, reset fov|pov|camera|binds|all'); pushLine('  items, set <name|type#|all> <count> (e.g. set flaskofarrowshield 1, set shurikens 99)');pushLine('  cap <name|type#|all> <0-99>  set the MAX you can carry of an item (e.g. cap shurikens 50)'); pushLine('  bow <0-45> | bow scope|noscope|enemy <0-45> | bow arrows <1-10> | bow show|off|player|all  (arrow spread + volley)'); pushLine('  matprobe start|show|find <nv> <pc>|reset|stop  (diagnostic: which GPU texture/mesh really uses the sword/pack texture)'); pushLine('  glow sword [on|off] (swing glow) | glow swing [on|off] (swing trail) | glow reset   — both default ON (vanilla)');pushLine('  stamina drain <%> (0 = never runs out, 200 = drains 2x) | stamina recover <%> (recovery speed) | stamina delay <sec> (0 = instant) | stamina show|off');pushLine('  damagetakenmultiplier <%>  scale damage the player takes (100 = normal, 60 = easy, 150 = hard, 0 = invincible) | damagetakenmultiplier show|off');pushLine('  maxhealth <n>  raise/lower the max HP ceiling only (default 150) | maxhealth show|reset');pushLine('  heal <n>|full  set current HP (clamped to max) — separate from maxhealth, use both together for a full refill');pushLine('  hardcoremode enable|disable  sets maxhealth to 1 (any hit can kill) | disable restores default max health');pushLine('  load <level>, test_level (C01 + a solid platform spawned under Hiro), restart (reload level), checkpoint (restart at last checkpoint), freecam enable|disable, max_fps <5-1000>|reset max_fps'); pushLine('  daynight night | daynight day  swap C01\'s sky to a real night skybox live (C01 only for now) | daynight show | reset daynight'); pushLine('  fov/pov also take +<n>/-<n> (relative). bind <key> <cmd>[; <cmd>][, <cmd>...], unbind <key>|all'); pushLine('    e.g. bind pageup pov +50   bind pagedown pov -50   bind k freecam enable , freecam disable'); pushLine('    hold (per toggle-group) = repeat that group while held; wait <sec> sets its rate'); pushLine('    e.g. bind pageup hold pov +5 ; wait 0.05    bind k hold pov +5 , pov -5  (hold only on the +5 side)'); pushLine('  show fov|pov|camera|binds|all (current values).  chain typed cmds with ; and use wait <sec> for a delay'); pushLine('  world count|types|near|clear|empty|hide|show|grass|prompts|find|stub  (world help for details)'); pushLine('  spawn hiro_table [x y z]  clone the table at you or at a position, with collision'); pushLine('  clear, help.  Tab=autocomplete/cycle, drag=select, Ctrl+C/V, wheel scroll'); return; }
    if (name === 'fov') {
      var rel = /^[+-]/.test(arg || '');
      var n = parseFloat(arg);
      if (isNaN(n)) { pushLine('usage: fov <5-170>  |  fov +<n> / fov -<n>  (relative, e.g. in a bind)'); return; }
      if (rel) n = curFovDeg() + n;
      n = Math.max(5, Math.min(170, n));
      setFovDeg(n); pushLine('fov = ' + Math.round(n * 10) / 10);
      send({ type: 'dc_save', key: 'fov', value: n });   // persist to globalUserSaveFile
      return;
    }
    if (name === 'pov') {
      var relp = /^[+-]/.test(arg || '');
      var p = parseFloat(arg);
      if (isNaN(p)) { pushLine('usage: pov <50-5000>  |  pov +<n> / pov -<n>  (relative; ~600 = default, bigger = farther)'); return; }
      if (relp) p = curPovDist() + p;
      p = Math.max(50, Math.min(5000, p));
      setPovDist(p); pushLine('pov = ' + Math.round(p));
      send({ type: 'dc_save', key: 'pov', value: p });
      return;
    }
    if (name === 'camera') {
      var toks = cmd.split(/\s+/).slice(1);
      if (toks.length === 0) { pushLine('usage: camera x<n> y<n> z<n>  (any subset/order, e.g. camera x10 z600)'); return; }
      var applied = [];
      for (var ci = 0; ci < toks.length; ci++) {
        var tkn = toks[ci].toLowerCase();
        var ax = tkn.charAt(0), num = parseFloat(tkn.slice(1));
        if ((ax === 'x' || ax === 'y' || ax === 'z') && isFinite(num)) {
          if (ax === 'x') camX = num; else if (ax === 'y') camY = num; else camZ = num;
          applied.push(ax + num);
        } else { pushLine('bad coordinate: ' + toks[ci] + ' (use x/y/z then a number, e.g. x10)'); }
      }
      if (applied.length) { pushLine('camera ' + applied.join(' ')); send({ type: 'dc_save', key: 'camera', value: { x: camX, y: camY, z: camZ } }); }
      return;
    }
    if (name === 'items' || name === 'inv') {
      var ipi = bestInvPlayer(); var inv = ipi ? ipi.inv : null; if (!inv) { pushLine('no inventory — load a level first'); return; }
      var n = inv.add(0x30).readU32(); var shown = 0;
      pushLine('inventory (' + n + ' slots) — name/type : count/max');
      for (var i = 0; i < n; i++) { try { var st = inv.add(0x34 + i * 4).readPointer();
        var c = st.readS32(), mx = st.add(4).readS32(), ty = st.add(8).readS32();
        if (c > 0 || ty === 5) { pushLine('  ' + itemLabel(ty) + '  :  ' + c + '/' + mx); shown++; } } catch (e) {} }
      pushLine('  (' + shown + ' held.  use: set <name|type#|all> <count>)');
      return;
    }
    if (name === 'set') {
      var toks = cmd.split(/\s+/).slice(1);
      if (toks.length < 2) { pushLine('usage: set all <n> | set <name> <n> | set type<#> <n>  (e.g. set shurikens 99, set smokebomb 99)'); return; }
      var ip = bestInvPlayer(); if (!ip) { pushLine('no inventory — load a level first'); return; }
      var inv = ip.inv, player = ip.player;
      var tgt = toks[0].toLowerCase(); var val = parseInt(toks[1], 10);
      if (!isFinite(val) || val < 0 || val > 9999) { pushLine('bad count: ' + toks[1]); return; }
      var wantType = null;
      if (tgt !== 'all') {
        wantType = resolveItemType(tgt);
        if (wantType === null) { pushLine('unknown item: ' + tgt + '  (type "set " + Tab for the list, or use type<#>)'); return; }
      }
      var n = inv.add(0x30).readU32(); var changed = 0;
      for (var i = 0; i < n; i++) { try { var st = inv.add(0x34 + i * 4).readPointer(); if (!realPtr(st)) continue;
        var mx = st.add(4).readS32(), ty = st.add(8).readS32();
        var hit = (tgt === 'all') ? (mx > 0) : (ty === wantType);   // 'all' fills EVERY slot (incl. empty ones)
        if (hit) { armStack(inv, player, st, ty, val, mx); changed++; } } catch (e) {} }
      if (changed === 0) pushLine('set ' + tgt + ' = ' + val + ': no matching item slot found (you may need to have picked it up at least once)');
      else pushLine('set ' + tgt + ' = ' + val + '  (' + changed + ' stack' + (changed === 1 ? '' : 's') + ' set)');
      return;
    }
    if (name === 'cap') {                                       // set the MAX you can carry (stack +4), 0-99
      var ctoks = cmd.split(/\s+/).slice(1);
      if (ctoks.length < 2) { pushLine('usage: cap all <0-99> | cap <name> <0-99> | cap type<#> <0-99>  (max you can hold; e.g. cap shurikens 50)'); return; }
      var cip = bestInvPlayer(); if (!cip) { pushLine('no inventory — load a level first'); return; }
      var cinv = cip.inv;
      var ctgt = ctoks[0].toLowerCase(); var cap = parseInt(ctoks[1], 10);
      if (!isFinite(cap) || cap < 0 || cap > 99) { pushLine('cap must be 0-99: ' + ctoks[1]); return; }
      var cWant = null;
      if (ctgt !== 'all') { cWant = resolveItemType(ctgt); if (cWant === null) { pushLine('unknown item: ' + ctgt + '  (type "cap " + Tab for the list, or use type<#>)'); return; } }
      var cn = cinv.add(0x30).readU32(); var cchanged = 0;
      for (var ci = 0; ci < cn; ci++) { try { var cst = cinv.add(0x34 + ci * 4).readPointer(); if (!realPtr(cst)) continue;
        var cmx = cst.add(4).readS32(), cty = cst.add(8).readS32();
        var chit = (ctgt === 'all') ? (cmx > 0) : (cty === cWant);
        if (chit) { cst.add(4).writeS32(cap); if (cst.add(0).readS32() > cap) cst.add(0).writeS32(cap); cchanged++; } } catch (e) {} }
      if (cchanged === 0) pushLine('cap ' + ctgt + ' = ' + cap + ': no matching item slot found (pick the item up at least once first)');
      else pushLine('cap ' + ctgt + ' = ' + cap + '  (' + cchanged + ' stack' + (cchanged === 1 ? '' : 's') + ' capped)');
      return;
    }
    if (name === 'health' || name === 'maxhealth') {
      var harg = (arg || '').toLowerCase();
      if (harg === 'reset' || harg === 'off' || harg === 'default') { healthSetMax(null); pushLine('max health reset to default (150)'); return; }
      if (harg === 'show' || harg === '') { showHealth(); return; }
      var hv = parseFloat(arg);
      if (!isFinite(hv) || hv <= 0 || hv > 100000) { pushLine('usage: maxhealth <n>  |  maxhealth show  |  maxhealth reset  (ceiling only -- use heal to fill up)'); return; }
      healthSetMax(hv);
      pushLine('max health = ' + hv + '  (current HP unchanged unless it now exceeds the new max)');
      return;
    }
    if (name === 'heal') {
      var healArg = (arg || '').toLowerCase();
      var hp0 = playerHP(); if (!hp0) { pushLine('heal: no player loaded'); return; }
      var target;
      if (healArg === 'full' || healArg === 'max' || healArg === '') { target = hp0.add(8).readFloat(); }
      else {
        target = parseFloat(arg);
        if (!isFinite(target) || target < 0) { pushLine('usage: heal <n>  |  heal full  (current HP only, clamped to max)'); return; }
      }
      var r = healSet(target);
      if (!r) { pushLine('heal failed'); return; }
      pushLine('healed to ' + r.cur.toFixed(1) + ' / ' + r.max.toFixed(1));
      return;
    }
    if (name === 'hardcoremode' || name === 'hardcore') {
      var hcArg = (arg || '').toLowerCase();
      if (hcArg === 'enable' || hcArg === 'on' || hcArg === '1') {
        hardcoreMode = true; healthSetMax(1);
        pushLine('hardcore mode ENABLED  (max health = 1 -- any hit can kill)');
        return;
      }
      if (hcArg === 'disable' || hcArg === 'off' || hcArg === '0') {
        hardcoreMode = false; healthSetMax(null);
        pushLine('hardcore mode disabled  (max health back to default)');
        return;
      }
      pushLine('hardcore mode ' + (hardcoreMode ? 'ON' : 'off') + '  (usage: hardcoremode enable | disable)');
      return;
    }
    if (name === 'max_fps' || name === 'maxfps') {
      var mf = (arg || '').toLowerCase();
      if (mf === 'reset' || mf === 'off' || mf === '0') { setMaxFps(0); pushLine('max_fps reset (uncapped)'); return; }
      var f = parseInt(arg, 10);
      if (!isFinite(f)) { pushLine('usage: max_fps <5-1000>   |   reset max_fps'); return; }
      setMaxFps(f); pushLine('max_fps = ' + maxFps + '  (frame cap on)');
      return;
    }
    if (name === 'reset') {
      var w = (arg || '').toLowerCase();
      if (w === 'maxfps') w = 'max_fps';
      var R = {   // one action per thing; `reset all` runs them all (no duplicated logic)
        fov: function () { resetFov(); send({ type: 'dc_save', key: 'fov', value: null }); },
        pov: function () { resetPov(); send({ type: 'dc_save', key: 'pov', value: null }); },
        camera: function () { resetCamera(); send({ type: 'dc_save', key: 'camera', value: null }); },
        max_fps: function () { setMaxFps(0); },
        binds: function () { binds = {}; saveBinds(); },
        bow: function () { bowSpread.scope = 0; bowSpread.noscope = 0; bowSpread.enemy = 0; bowSpread.all = false; bowArrows = 1; bowSpeed = 1; },
        stamina: function () { staminaSetDrain(null); staminaSetRecover(null); staminaSetDelay(null); },
        damagetakenmultiplier: function () { dtmSet(null); },
        maxhealth: function () { healthSetMax(null); },
        hardcoremode: function () { hardcoreMode = false; healthSetMax(null); },
        daynight: function () { setDaynight(false); send({ type: 'dc_save', key: 'daynight', value: null }); },
      };
      if (w === 'all') { for (var rk in R) R[rk](); pushLine('all settings reset (fov, pov, camera, max_fps, bow accuracy, stamina, damage-taken, max health, hardcore mode, daynight, binds cleared)'); return; }
      if (R[w]) { R[w](); pushLine(w + ' reset to default'); return; }
      pushLine('usage: reset fov | pov | camera | max_fps | bow | stamina | damagetakenmultiplier | maxhealth | hardcoremode | daynight | binds | all'); return;
    }
    if (name === 'daynight') {
      var dnArg = (arg || '').toLowerCase();
      if (dnArg === 'reset' || dnArg === 'off' || dnArg === 'day') { setDaynight(false); send({ type: 'dc_save', key: 'daynight', value: null }); pushLine('daynight = day (default)'); return; }
      if (dnArg === 'show' || dnArg === '') { pushLine(daynightStatus()); return; }
      if (dnArg === 'night') {
        setDaynight(true); pushLine(daynightStatus() + '  (C01 only for now — load/reload it if you\'re not already there)');
        send({ type: 'dc_save', key: 'daynight', value: true });
        return;
      }
      pushLine('usage: daynight night | day | reset | show  (currently swaps C01\'s sky only)'); return;
    }
    if (name === 'show') {
      var sw = (arg || '').toLowerCase();
      var fovS = function () { return 'fov = ' + (Math.round(curFovDeg() * 10) / 10) + (fovDegCur === null ? '  (default)' : ''); };
      var povS = function () { return 'pov = ' + Math.round(curPovDist()) + (povDist === null ? '  (default)' : ''); };
      var camS = function () { return 'camera  x=' + (camX === null ? 'default' : camX) + '  y=' + (camY === null ? 'default' : camY) + '  z=' + (camZ === null ? 'default' : camZ); };
      if (sw === 'fov') { pushLine(fovS()); return; }
      if (sw === 'pov') { pushLine(povS()); return; }
      if (sw === 'camera') { pushLine(camS()); return; }
      var bowS = function () { return 'bow accuracy  scope = ' + bowSpread.scope + ' deg' + (bowSpread.scope === 0 ? ' (perfect)' : '') +
        '   noscope = ' + bowSpread.noscope + ' deg' + (bowSpread.noscope === 0 ? ' (perfect)' : '') +
        '   arrows/shot = ' + bowArrows + '   applies to ' + (bowSpread.all ? 'ALL archers' : 'player only'); };
      if (sw === 'binds') { listBinds(); return; }
      if (sw === 'bow') { pushLine(bowS()); pushLine('  quick-shot owner detect: ' + bowQuickHits + '/' + bowQuickTotal); return; }
      if (sw === 'stamina') { showStamina(); return; }
      if (sw === 'damagetakenmultiplier' || sw === 'dtm') { showDtm(); return; }
      if (sw === 'health' || sw === 'maxhealth') { showHealth(); return; }
      if (sw === 'hardcoremode' || sw === 'hardcore') { pushLine('hardcore mode = ' + (hardcoreMode ? 'ON' : 'off')); return; }
      if (sw === 'daynight') { pushLine(daynightStatus()); return; }
      if (sw === '' || sw === 'all') { pushLine(fovS()); pushLine(povS()); pushLine(camS()); pushLine(bowS()); showStamina(); showDtm(); showHealth(); pushLine('hardcore mode = ' + (hardcoreMode ? 'ON' : 'off')); pushLine(daynightStatus()); listBinds(); return; }
      pushLine('usage: show fov | pov | camera | bow | stamina | damagetakenmultiplier | maxhealth | hardcoremode | daynight | binds | all');
      return;
    }
    if (name === 'bind') {
      var toks = cmd.split(/\s+/);
      if (toks.length < 2) { listBinds(); return; }
      if (toks.length < 3) { pushLine('usage: bind <key> <cmd> [; <cmd>] [, <cmd> ...]   e.g. bind pageup pov +50   |   bind k freecam enable , freecam disable'); return; }
      var bm = cmd.match(/^\S+\s+(\S+)\s+([\s\S]+)$/);        // bind <key> <rest...>
      var res = registerBind(bm[1], bm[2]);
      pushLine(res[1]);
      if (res[0]) saveBinds();
      return;
    }
    if (name === 'unbind') {
      var uk = (arg || '').toLowerCase();
      if (uk === 'all') { binds = {}; saveBinds(); pushLine('all binds cleared'); return; }
      var uvk = keyToVk(uk);
      if (uvk !== null && binds[uvk]) { delete binds[uvk]; saveBinds(); pushLine('unbound ' + uk); }
      else pushLine('no bind on ' + (arg || '?') + '  (type "bind" to list)');
      return;
    }
    if (name === 'stamina') {
      var sp = cmd.split(/\s+/);                       // stamina <sub> <percent>
      var sub = (sp[1] || '').toLowerCase();
      if (sub === '' || sub === 'show') { showStamina(); return; }
      if (sub === 'off' || sub === 'reset' || sub === 'default') { staminaSetDrain(null); staminaSetRecover(null); staminaSetDelay(null); pushLine('stamina → default (drain 100%, recover 100%, delay default)'); return; }
      var isDelay = (sub === 'delay') || ((sub === 'recover' || sub === 'recovery') && (sp[2] || '').toLowerCase() === 'delay');
      if (isDelay) {
        var dtok = (sub === 'delay') ? (sp[2] || '') : (sp[3] || '');
        if (dtok.toLowerCase() === 'off' || dtok.toLowerCase() === 'default') { staminaSetDelay(null); pushLine('stamina delay → game default'); return; }
        var dv = parseFloat(dtok);
        if (!isFinite(dv) || dv < 0) { pushLine('usage: stamina delay <seconds>   (0 = recover instantly, off = game default)'); return; }
        staminaSetDelay(dv); pushLine('stamina delay → ' + dv + 's' + (dv === 0 ? '   (instant)' : ''));
        return;
      }
      if (sub === 'drain' || sub === 'recover' || sub === 'recovery') {
        var vt = (sp[2] || '').toLowerCase();
        var v = (vt === 'off' || vt === 'default') ? 100 : parseFloat(sp[2]);
        if (!isFinite(v) || v < 0) { pushLine('usage: stamina ' + (sub === 'drain' ? 'drain' : 'recover') + ' <percent>   (100 = default)'); return; }
        if (sub === 'drain') { staminaSetDrain(v / 100); pushLine('stamina drain → ' + v + '%' + (v === 0 ? '   (infinite sprint)' : v < 100 ? '   (drains slower / lasts longer)' : v > 100 ? '   (drains faster)' : '   (default)')); }
        else { staminaSetRecover(v / 100); pushLine('stamina recover → ' + v + '%' + (v === 0 ? '   (never recovers)' : v < 100 ? '   (recovers slower)' : v > 100 ? '   (recovers faster)' : '   (default)')); }
        return;
      }
      pushLine('usage: stamina drain <%> | stamina recover <%> | stamina delay <sec> | stamina show | stamina off');
      return;
    }
    if (name === 'damagetakenmultiplier' || name === 'dtm') {
      var dp = cmd.split(/\s+/);
      var dsub = (dp[1] || '').toLowerCase();
      if (dsub === '' || dsub === 'show') { showDtm(); return; }
      if (dsub === 'off' || dsub === 'reset' || dsub === 'default') { dtmSet(null); pushLine('damage taken multiplier → 100%  (default / normal)'); return; }
      var dvv = parseFloat(dp[1]);
      if (!isFinite(dvv) || dvv < 0) { pushLine('usage: damagetakenmultiplier <percent>   (100 = normal, 60 = easy, 150 = hard, 0 = invincible)'); return; }
      dtmSet(dvv / 100);
      pushLine('damage taken multiplier → ' + dvv + '%' + (dvv === 0 ? '   (invincible)' : dvv < 100 ? '   (easier)' : dvv > 100 ? '   (harder)' : '   (normal)'));
      return;
    }
    pushLine('unknown command: ' + name);
  }
  function copySelection() {                                 // copy the char-range selection (no panel message)
    var o = selOrdered(); if (!o) return;
    var lo = o[0], hi = o[1], parts = [];
    for (var l = lo.l; l <= hi.l && l < S.lines.length; l++) {
      var s = S.lines[l];
      var c0 = (l === lo.l) ? lo.c : 0, c1 = (l === hi.l) ? hi.c : s.length;
      parts.push(s.substring(c0, c1));
    }
    var txt = parts.join('\r\n');
    if (txt.length) setClipboard(txt);
  }
  function pasteClipboard() {                                // paste clipboard into the input line
    var t = getClipboard(); if (!t) return;
    t = t.replace(/[\r\n\t]+/g, ' ');
    S.input = (S.input + t).slice(0, 200); compIdx = 0;
  }
  setInterval(function () {
    S.focused = gameFocused();
    if (!S.focused) { return; }   // game not the active window -> ignore keys (you're typing elsewhere)
    if (!S.open) {                                            // console closed: fire key binds, C opens
      var _now = Date.now();
      for (var bvk in binds) {
        var b = binds[bvk], vkn = bvk | 0;
        if (edge(vkn)) {                                     // press/hold start: run current group, advance toggle
          var gi = b.idx; b.idx = (b.idx + 1) % b.groups.length;
          runGroup(vkn, gi);
          var g = b.groups[gi];
          if (g.hold) { b.activeIdx = gi; b.holding = true; b.nextFire = _now + Math.max(30, g.interval); }
          else b.holding = false;                           // this group is a single press -> no repeat
        } else if (b.holding) {                             // active group is a hold group -> repeat while held
          if (keyDown(vkn)) { var ag = b.groups[b.activeIdx]; if (_now >= b.nextFire) { runGroup(vkn, b.activeIdx); b.nextFire = _now + Math.max(30, ag.interval); } }
          else b.holding = false;                           // released -> stop repeating (next press = next toggle)
        }
      }
      if (edge(0x43)) setOpen(true);
      return;
    }
    // While the shading panel's name field is open it owns the keyboard, so typing a preset name
    // doesn't also land in the command line. ESC cancels the field before it closes the console.
    if (plEntry) {
      if (edge(0x1B)) { plEntry = null; plEntryText = ''; return; }
      if (edge(0x0D)) { plEntryCommit(); return; }
      if (repeat(0x08)) { plEntryKey(''); return; }
      var _psh = keyDown(0x10);
      for (var pi = 0; pi < TYPE_VKS.length; pi++) {
        var pvk = TYPE_VKS[pi];
        if (repeat(pvk)) { var pch = vkToChar(pvk, _psh); if (pch !== null) plEntryKey(pch); }
      }
      return;
    }
    if (edge(0x1B)) { setOpen(false); return; }               // ESC closes
    if (keyDown(0x11)) {                                       // Ctrl held: copy/paste, no typing
      if (edge(0x43)) copySelection();                        // Ctrl+C
      else if (edge(0x56)) pasteClipboard();                  // Ctrl+V
      return;
    }
    var _cc = completionCtx();                                    // live suggestions for arrow-select + Tab
    if (edge(0x26)) { if (_cc.list.length) compIdx = (compIdx - 1 + _cc.list.length) % _cc.list.length; return; }   // Up: previous suggestion
    if (edge(0x28)) { if (_cc.list.length) compIdx = (compIdx + 1) % _cc.list.length; return; }                     // Down: next suggestion
    if (edge(0x09)) { if (_cc.list.length) { S.input = _cc.base + _cc.list[compIdx] + ' '; compIdx = 0; } return; } // Tab: accept selected + trailing space
    if (repeat(0x08)) { S.input = S.input.slice(0, -1); compIdx = 0; return; }   // backspace auto-repeats
    if (edge(0x0D)) { var _line = S.input; S.input = ''; compIdx = 0; runSequence(_line.split(';'), 0); return; }
    var _sh = keyDown(0x10);                              // Shift held
    for (var ti = 0; ti < TYPE_VKS.length; ti++) {        // layout-correct typing (see vkToChar)
      var vk = TYPE_VKS[ti];
      if (repeat(vk)) { var ch = vkToChar(vk, _sh); if (ch !== null && S.input.length < 120) { S.input += ch; compIdx = 0; } }
    }
  }, 30);

  // Minimal RPC so the launcher can query/toggle if needed.
  rpc.exports.dcSetFpsOverlay = function (n) { setFpsOverlay(n); return { ok: true, level: fpsOverlay }; };
  // Armed by runtime_hooks at startup, before the game has created any shaders. Arming later is
  // useless: shaders are created once and cached, so a reload reuses them unpatched.
  rpc.exports.dcSetFxPatch = function (n) {
    ltFxPatch = Math.max(0.1, Math.min(16, n)); ltFxPatched = 0;
    return { ok: true, factor: ltFxPatch };
  };
  rpc.exports.dcIsOpen = function () { return { open: S.open }; };
  /* Is a scene actually up? The same pointer chain the baked-platform code uses to tell "level
     still loading" from "level live": global 0x863810 -> +0xa8 -> +0x98 is the main room, and it is
     null until a scene has finished loading. This is what makes an automatic `load` safe -- issuing
     one during startup calls ChangeLevel on a game that has not built a scene yet. */
  /* CUSTOM LEVELS FROM THE GAME'S OWN MENU.
     A menu entry's Scene="..." is resolved by two functions -- 0x678c50 (writes 0x9deb1c) and
     0x678d10 (writes 0x9deb20, m_eUpcomingLevel). Each takes the name as its only argument and
     walks the scene table at 0x8332bc from index 1 to 24, comparing every stored PATH against it,
     then writes the index it matched. A custom level appears in none of those paths, so the load
     began and fell back to the main menu.
     The table cannot grow -- it is exactly 25 entries and index 25 onwards is other data -- but
     index 24 is the unshipped C02_Demo scene and is free. Pointing it at the requested level just
     before the walk makes the walk find it there. No shipped chapter is borrowed, and the number of
     levels that can be offered is not limited by the table. */
  var SCENE_TABLE = 0x8332bc, SCENE_FREE = 24;
  var menuScenes = {};        // lowercased level name -> scene path
  var menuSceneStrs = [];     // the engine keeps the pointer: these must outlive the call
  rpc.exports.dcSetMenuScenes = function (rows) {
    menuScenes = {};
    (rows || []).forEach(function (r) {
      if (r && r.level && r.path) menuScenes[String(r.level).toLowerCase()] = String(r.path);
    });
    var n = Object.keys(menuScenes).length;
    if (n) log('menu scenes: ' + n + ' custom level(s) reachable from the game menu');
    return { ok: true, count: n };
  };
  /* The argument is a name; it arrives either as a char* or as a string object whose first dword
     points at the characters. Both shapes are tried, and anything unprintable is ignored. */
  function menuSceneName(p) {
    var tries = [p];
    try { tries.push(p.readPointer()); } catch (e) { }
    for (var i = 0; i < tries.length; i++) {
      try {
        var s = tries[i].readCString();
        if (s && s.length && s.length < 128 && /^[\x20-\x7e]+$/.test(s)) return s;
      } catch (e) { }
    }
    return null;
  }
  /* THE SERVER LIST, drawn by the console so it can show live numbers.
     `servers` prints it, `servers <text>` filters it, `join <n>` joins. The menu's Servers button
     calls openServerList(), which opens the console with the list already on screen. */
  /* ONE implementation of "load a custom level". The `load` command and the menu's server
     entries both come here: the scene table at 0x8332c4 holds 23 path pointers and slot 22
     (C02_Demo, referenced by the exe and never shipped) is free, so it is pointed at this level's
     path and load index 24 is asked for. Returns false, having said why, when the level is not in
     the game folder -- repointing the slot at a path with no file behind it takes the game down
     with no message. */
  /* Load a level by NAME, shipped or custom. ⚠ A SHIPPED level must not go through the custom
     path: the menu pick called customLoadByName('C01'), which builds its path from the name while
     the real file is C01_NinjaVillage_Main.gms -- and a scene slot pointed at a path with no file
     behind it takes the game down with no message, which is what "the one instance closed when i
     clicked on the server" was. Shipped names live in LEVEL_MAP, so they are tried first. */
  /* ---- TAKE THE CLONE OUT BEFORE THE LEVEL GOES ------------------------------------------
     A clone is an object in the level, and its items are objects the level owns. When the level is
     torn down they go with it -- but only once. A clone still in the draw path when that happens
     took the game down on the pool's double-free assert (0x437e56), 28ms after the load started.
     So it is retired the way `p2 clear` retires it, while everything is still valid, and then
     every pointer to it is dropped. */
  function p2RetireClone(why) {
    var had = !!(p2Last && p2Last.gB) || !!p2Follow;
    try {
      if (p2Last && p2Last.gB) {
        p2Last.gB.add(0x58).writeU16(0);                 // out of the draw path
        var ccR = tlU32(p2Last.gB, 0x3c) >>> 0;
        if (ccR & 0x1000) p2Last.gB.add(0x3c).writeU32((ccR & ~0x1000) >>> 0);
      }
    } catch (eR) { }
    p2Follow = null;
    p2Last = null;
    p2NetPid = null;
    p2NetOwned = false;
    p2NetPlacedOnce = false;
    p2NetGoneAt = 0;
    p2NetArmAt = 0;
    p2NetAutoTries = 0;
    p2SmPos = null;
    p2SmLast = 0;
    if (had) log('p2: the clone was retired before ' + why + ' (its level is going away)');
  }

  function loadLevelByName(want) {
    var key = String(want || '').toLowerCase().replace(/[^a-z0-9]/g, '');
    if (!key) return false;
    p2RetireClone('loading ' + key);
    var li = LEVEL_MAP[key];
    if (li) {
      pushLine('loading ' + key + ' ...');
      pendingLoad = li; lastLoaded = li; setOpen(false);
      return true;
    }
    return customLoadByName(want);
  }
  function customLoadByName(want) {
    var raw = String(want || '').trim();
    p2RetireClone('loading ' + raw);
    var letters = raw.replace(/[^A-Za-z0-9]/g, '');
    if (letters.length < 3) {
      pushLine('unknown level: ' + raw + '  (type "load " then Tab for the list)');
      return false;
    }
    var BS = String.fromCharCode(92);
    var mapped = CUSTOM_PATHS[raw.toLowerCase().replace(/[^a-z0-9]/g, '')];
    var code = mapped ? mapped.split(BS)[1] : letters.slice(0, 3).toUpperCase();
    var cpath = mapped || ('Locations' + BS + code + BS + raw + '.gms');
    /* Check the level is actually THERE first. Repointing the scene slot at a path with no file
       behind it takes the game down with no message -- which is exactly what happened to a level
       that lives in Mod Studio's own store and had not been staged into the game for this
       session. A typo did the same. Better to say so and stay in the console. */
    try {
      var exe = Process.enumerateModules()[0].path;
      var dir = exe.substring(0, exe.lastIndexOf(BS));
      var stem = cpath.slice(cpath.lastIndexOf(BS) + 1).replace(/\.gms$/i, '');
      var zip = dir + BS + 'Scenes' + BS + 'Locations' + BS + code + BS + stem + '.zip';
      // Opening a missing file does not reliably throw, so READ from it: a scene slot pointed at
      // a path with no file behind it takes the game down with no message.
      var fh = new File(zip, 'rb');
      var probe = null;
      try { probe = fh.readBytes ? fh.readBytes(4) : null; } catch (e) { probe = null; }
      try { fh.close(); } catch (e) { }
      if (probe !== null && probe.byteLength === 0) throw new Error('no such level file');
    } catch (e) {
      pushLine('load: ' + raw + ' is not in the game folder.');
      pushLine('  A level you are editing lives in Mod Studio until you play it —');
      pushLine('  use Build & Play there, which puts it in place for the session.');
      return false;
    }
    try {
      levelCustomStr = Memory.allocAnsiString(cpath);   // kept alive: the engine holds the pointer
      var cslot = ptr(dcva(0x8332c4)).add(22 * 4);
      Memory.protect(cslot, 4, 'rw-');
      cslot.writePointer(levelCustomStr);
    } catch (e) { pushLine('load: could not set the custom slot (' + e + ')'); return; }
    pushLine('loading custom level ' + raw + '  (' + cpath + ')');
    pushLine('  if this is not a level you minted, it will fail — check the name');
    pendingLoad = 24; lastLoaded = 24; setOpen(false);   // slot 22 -> load index 24
    return true;
  }

  /* THE LIST KEEPS ITSELF UP TO DATE WHILE YOU ARE LOOKING AT IT.
     The author: "we need too update what level it is in the server browser innside mini ninjas. and we
     need too update display on how manny are in a server how can we do that in a low resource
     intensive way".
     It used to be a snapshot: `servers` pushed a block of text into the scrollback and that text
     never changed again, so the level and the player count were whatever they had been when you
     typed it. Now the block is REPLACED in place whenever fresh data arrives.
     The cheap part is that nothing happens unless the block is still the last thing on screen:
     the worker is asked for a refresh only while the list is live, and the moment anything else is
     printed (or the console is closed) the live block is forgotten and the asking stops. So the
     cost is one UDP question per server per refresh while you are reading the list, and exactly
     nothing the rest of the time. */
  var serversLive = null;      // { q, start, end, head } while the block is the last thing printed
  var serversPoll = 0;

  function serversRemember(q, start) {
    serversLive = { q: q, start: start, end: S.lines.length, head: S.lines[start] };
    if (!serversPoll) serversPoll = setTimeout(serversAskAgain, 1500);
    try { if (typeof globalThis.__mpRefresh === 'function') globalThis.__mpRefresh(); } catch (e) { }
  }

  function serversAskAgain() {
    if (!serversLive || !S.open) { serversPoll = 0; return; }
    try { if (typeof globalThis.__mpRefresh === 'function') globalThis.__mpRefresh(); } catch (e) { }
    serversPoll = setTimeout(serversAskAgain, 1500);
  }

  /* Called by the multiplayer side every time it has a fresh list. */
  globalThis.__mpServersChanged = function () {
    if (!serversLive || !S.open) return;
    try { showServers(serversLive.q, true); } catch (e) { }
  };

  function showServers(search, replacing) {
    var list = globalThis.__mpServers || [];
    if (!globalThis.__mpJoin) {
      pushLine('servers: this copy was started without multiplayer.');
      pushLine('  Open copies from the Mod Studio Servers panel, or add --mp-browse to the hooks.');
      return;
    }
    var q = String(search || '').trim().toLowerCase();
    if (replacing && serversLive) {
      /* ⚠ Only if the block is still the last thing in the buffer AND still reads like ours.
         Anything else printed since (a log line, another command) means the user has moved on, and
         splicing then would eat someone else's text. The buffer also drops its oldest line at 200,
         which shifts every index -- the head check catches that too. */
      if (S.lines.length !== serversLive.end ||
          S.lines[serversLive.start] !== serversLive.head) {
        serversLive = null;
        return;
      }
      S.lines.splice(serversLive.start, serversLive.end - serversLive.start);
    } else {
      serversLive = null;
    }
    var blockStart = S.lines.length;
    var shown = [];
    for (var i = 0; i < list.length; i++) {
      var sv = list[i];
      var hay = ((sv.name || '') + ' ' + (sv.level || '')).toLowerCase();
      if (!q || hay.indexOf(q) >= 0) shown.push({ n: i + 1, sv: sv });
    }
    if (!list.length) {
      pushLine('servers: none running. Start one in the Mini Ninjas server window.');
      serversRemember(q, blockStart);
      return;
    }
    if (!shown.length) {
      pushLine('servers: nothing matches "' + q + '"');
      serversRemember(q, blockStart);
      return;
    }
    pushLine(q ? ('servers matching "' + q + '":') : 'servers:');
    pushLine('   #  name                     players   level            ping');
    for (var k = 0; k < shown.length; k++) {
      var r = shown[k], v = r.sv;
      var nm = String(v.name || '(unnamed)');
      while (nm.length < 24) nm += ' ';
      var pl = (v.players || 0) + '/' + (v.max || 0);
      while (pl.length < 9) pl += ' ';
      var lv = String(v.level || '-');
      while (lv.length < 16) lv += ' ';
      pushLine('  ' + (r.n < 10 ? ' ' : '') + r.n + '  ' + nm + ' ' + pl + ' ' + lv + ' ' +
               (v.ping === null || v.ping === undefined ? 'not answering' : v.ping + ' ms'));
    }
    pushLine('join <n> to play   ·   servers <text> to search');
    serversRemember(q, blockStart);
  }
  function openServerList() {
    // Logged so hooks.log answers "did the menu button reach us, and did it have anything to
    // show?" without anybody having to describe what they saw.
    try {
      var n = (globalThis.__mpServers || []).length;
      // ask every session for its level again, now: by the time a row is clicked the list is
      // the servers' own answer rather than whatever the page was written with
      try { if (typeof globalThis.__mpRefresh === 'function') globalThis.__mpRefresh(); } catch (eR) { }
      log('servers: menu button -> opening the list (' + n + ' server(s) known, armed=' +
          (typeof globalThis.__mpJoin === 'function') + ')');
      if (!S.open) setOpen(true);
      pushLine('');
      showServers('');
    } catch (e) { log('servers: opening the list threw ' + e); }
  }
  function menuSceneArm(name) {
    var p = menuScenes[String(name || '').toLowerCase()];
    if (!p) return false;
    try {
      var sp = Memory.allocAnsiString(p);
      menuSceneStrs.push(sp);
      var cell = ptr(dcva(SCENE_TABLE)).add(SCENE_FREE * 4);
      Memory.protect(cell, 4, 'rw-');
      cell.writePointer(sp);
      log('menu scenes: ' + name + ' -> index ' + SCENE_FREE + ' (' + p + ')');
      return true;
    } catch (e) {
      log('menu scenes: could not arm ' + name + ' (' + e + ')');
      return false;
    }
  }
  /* The menu asks for a scene by name here. Two jobs:
       - a custom level borrows the free slot (menuSceneArm), then the call goes through;
       - the Servers button's sentinel name opens the server list and the call is DROPPED.
     Dropping it is why this REPLACES the function instead of attaching to it: an attach cannot
     stop the call, so the engine went looking for a scene called MP_Servers, found none and
     bounced back to the menu -- the loading flash the author saw. replaceFast hands back a pointer to the
     original, so everything else behaves exactly as before. */
  [0x678c50, 0x678d10].forEach(function (addr) {
    try {
      var target = dcva(addr);
      var orig = {};
      var impl = new NativeCallback(function (namePtr) {
        var nm = null;
        try { nm = menuSceneName(namePtr); } catch (e) { }
        // A server entry on the menu's Servers page. The name carries the session's id; joining
        // is ours to do, so the engine never hears about this "scene" at all -- the level that
        // loads afterwards is the session's own, asked for once we are in.
        var low = nm ? String(nm).toLowerCase() : '';
        if (low.indexOf('mp_join_') === 0) {
          // MP_Join_<session id>@<level>. The level is right here, so load it the way the
          // Custom levels button does -- one implementation, and it does not depend on the
          // session answering first. Joining happens alongside; a session that has stopped costs
          // the multiplayer, not the level.
          var tail = String(nm).slice('MP_Join_'.length);
          var at = tail.indexOf('@');
          var sid = at >= 0 ? tail.slice(0, at) : tail;
          var lvl = at >= 0 ? tail.slice(at + 1) : '';
          /* ⚠ THE SESSION DECIDES, NOT THE ENTRY'S NAME. The level is baked into MP_Join_<id>@<level>
             when the Servers page is WRITTEN, so a copy that has been sitting open while the server
             changed level clicks with the old name and loads the level the session has left. The author:
             "i want the game too ask the server what level too load when you click on the server
             too connect".
             __mpServers is the worker's live list -- it asks every session with a `hello` and the
             list is refreshed when this page opens -- so its level is the server's own answer. The
             baked name is only the fallback for a copy with no list at all. */
          var liveLvl = '';
          try {
            var svList = globalThis.__mpServers || [];
            for (var svi = 0; svi < svList.length; svi++) {
              if (String(svList[svi].id) === String(sid)) {
                liveLvl = String(svList[svi].level || '');
                break;
              }
            }
          } catch (eLv) { }
          if (liveLvl && liveLvl !== lvl) {
            log('servers: the page name says ' + (lvl ? "'" + lvl + "'" : '(no level)') +
                " but the session answers '" + liveLvl + "' -- loading the session's");
            lvl = liveLvl;
          }
          log('servers: menu picked session ' + sid + (lvl ? " on '" + lvl + "'" : '') +
              (liveLvl ? ' (from the session)' : ' (from the page name)'));
          var joined = false;
          try {
            if (typeof globalThis.__mpJoinId === 'function') {
              /* PASS THE LEVEL and load it here, at once. Two regressions came from not doing
                 this: with '' the worker owned the load and nothing happened for seconds ("cant
                 join server"), and in between the engine took the swallowed scene request as scene
                 0 and reloaded the MENU first ("it reloads the menu then does another load").
                 Loading here is instant, and the worker still fixes up the rare case where the
                 page's level is out of date, because it compares the session's level with this one. */
              globalThis.__mpJoinId(sid, lvl);
              joined = true;
            } else {
              if (!S.open) setOpen(true);
              pushLine('servers: this copy was started without multiplayer.');
            }
          } catch (e) { log('servers: join threw ' + e); }
          /* THE SESSION IS THE AUTHORITY, NOT THE PAGE. The Servers page is a file snapshot, so
             its level can be out of date -- a page written while the session was on C01 loaded C01
             here and the session's real level a moment later, which is the "it opened c01 then
             opened the right custom level" double load. When multiplayer is on, the worker asks the
             session and loads what it answers; the page's level is only a fallback for a copy
             started without multiplayer. */
          if (lvl) {
            try {
              if (!loadLevelByName(lvl)) {
                if (!S.open) setOpen(true);
                pushLine('servers: ' + lvl + ' is not in the game folder yet.');
              }
            } catch (e) { log('servers: load threw ' + e); }
          }
          return 0;
        }
        if (low === 'mp_servers') {        // the older sentinel, kept so an old menu still works
          try { openServerList(); } catch (e) { }
          return 0;
        }
        try { if (nm) menuSceneArm(nm); } catch (e) { }
        return orig.f(namePtr);
      }, 'int', ['pointer'], 'mscdecl');
      menuSceneStrs.push(impl);           // kept alive for the life of the script
      if (typeof Interceptor.replaceFast === 'function') {
        orig.f = new NativeFunction(Interceptor.replaceFast(target, impl), 'int', ['pointer'],
                                    'mscdecl');
      } else {
        // older frida: fall back to watching it. The sentinel then still flashes a load.
        Interceptor.attach(target, {
          onEnter: function () {
            try {
              var nm2 = menuSceneName(this.context.esp.add(4).readPointer());
              if (!nm2) return;
              if (String(nm2).toLowerCase() === 'mp_servers') { openServerList(); return; }
              menuSceneArm(nm2);
            } catch (e) { }
          }
        });
      }
    } catch (e) { log('menu scenes: could not hook ' + addr.toString(16) + ' (' + e + ')'); }
  });


  rpc.exports.dcSetCustomLevels = function (list) {
    /* Accepts either plain names or {n:name, p:'Locations\CODE\stem.gms'} pairs. The pairs matter:
       a scene's folder code is an internal id and is NOT derived from its name any more, so
       "scene1" can live in S01 and "scene2" in S02 instead of both colliding on SCE. Without the
       map the console would have to guess the folder from the name and would guess wrong. */
    CUSTOM_LEVELS = []; CUSTOM_PATHS = {};
    (list || []).forEach(function (it) {
      var nm = (typeof it === 'string') ? it : (it && it.n);
      if (!nm) return;
      CUSTOM_LEVELS.push(nm);
      var key = String(nm).toLowerCase().replace(/[^a-z0-9]/g, '');
      if (it && it.p) CUSTOM_PATHS[key] = it.p;
    });
    return { ok: true, count: CUSTOM_LEVELS.length };
  };
  rpc.exports.dcSetSolidPrims = function (list) {
    // MERGE, never wipe. This used to clear solidCaught/solidDone on every push -- and the push
    // arrives while the game is running, sometimes after the level has already loaded. Clearing the
    // catches then threw away the only chance to register those props: CalcCenSize has already run
    // for them and does not run again until the next load, so whichever props were registered
    // before the push stayed solid and the rest were walk-through for good.
    var want = {};
    (list || []).forEach(function (p) { want[parseInt(p, 10)] = 1; });
    for (var k in solidCaught) if (!want[k]) delete solidCaught[k];
    for (var k2 in solidDone) if (!want[k2]) delete solidDone[k2];
    solidWanted = want;
    return { ok: true, count: Object.keys(solidWanted).length };
  };
  rpc.exports.dcSceneReady = function () {
    try {
      var g = tlU32(0x863810, 0), p1 = tlU32(g, 0xa8), mainRoom = tlU32(p1, 0x98);
      return { ready: !ptr(mainRoom || 0).isNull() };
    } catch (e) { return { ready: false, err: String(e) }; }
  };
  rpc.exports.dcOpen = function () { setOpen(true); return { ok: true }; };
  rpc.exports.dcClose = function () { setOpen(false); return { ok: true }; };
  // Scriptable command execution for automated live testing (Python drives the console without typing).
  // The last n console lines. `world find` and friends print across later frames, so the lines a
  // command returns immediately are not its answer; a script asks again once the scan has run.
  rpc.exports.dcTail = function (n) { return S.lines.slice(-(n || 30)); };
  rpc.exports.dcRunCmd = function (raw) {
    var before = S.lines.length;
    try { runCommand(raw); } catch (e) { return { ok: false, err: '' + e }; }
    return { ok: true, lines: S.lines.slice(before) };
  };
  // Raw peek at the player's ZHitpoints struct, for diagnosing the maxhealth/heart-HUD mismatch live.
  rpc.exports.dcPeekHp = function () {
    var hp = playerHP(); if (!hp) return { ok: false };
    try {
      return { ok: true, cur: hp.add(4).readFloat(), max: hp.add(8).readFloat(),
               autoHealMax: hp.add(28).readFloat(), isPlayer: hp.add(32).readU8() };
    } catch (e) { return { ok: false, err: '' + e }; }
  };

  /* ---------- bodies for other players ----------
     Multiplayer needs exactly two things from the spawn machinery: make me a visible object at a
     world position, and move it. Both are the console's own proven path (worldSpawnTable ->
     DuplicateInit -> dynamic quadtree); nothing new is derived here, and the console's own `spawn`
     keeps using the same function.
     ⚠ Call these from frida's thread (a setInterval), never from inside EndScene: the clone path
     trips debug INT3s, which are fatal on the game's render thread and catchable on ours. */
  globalThis.__mpSpawnBody = function (pos, prim) {
    try {
      worldLastSpawnBg = null;
      worldSpawnTable(pos, prim || 0, null, null, true);     // drawn, never registered
      return worldLastSpawnBg || null;
    } catch (e) { log('mp body: spawn threw ' + e); return null; }
  };
  globalThis.__mpMoveBody = function (bg, pos) {
    // +0x24/28/2c is the base geom's world position -- the same three floats AddDynamicGeom reads
    // and tlFindDonor compares against the player, so it is the position the engine itself uses.
    try {
      if (!bg || bg.isNull()) return false;
      // Only when it actually moved: the fewer writes the engine sees mid-frame, the better.
      var cur = [bg.add(0x24).readFloat(), bg.add(0x28).readFloat(), bg.add(0x2c).readFloat()];
      if (Math.abs(cur[0] - pos[0]) < 1 && Math.abs(cur[1] - pos[1]) < 1 &&
          Math.abs(cur[2] - pos[2]) < 1) return true;
      bg.add(0x24).writeFloat(pos[0]);
      bg.add(0x28).writeFloat(pos[1]);
      bg.add(0x2c).writeFloat(pos[2]);
      return true;
    } catch (e) { return false; }
  };
  /* Is this still a live actor? The vtable AND the geom backlink, which is the same pair the
     sweep trusts -- freed memory often still holds the old vtable, the backlink rarely survives. */
  globalThis.__mpActorOk = function (zg) {
    try {
      var p = ptr(zg);
      if (p.isNull() || worldU32(p, 0) !== 0x78adf4) return false;
      var bg = worldU32(p, 0x4);
      return !!bg && worldU32(bg, 0x60) === p.toUInt32();
    } catch (e) { return false; }
  };
  /* Where an ACTOR actually is. An actor keeps its position on the wrapper (+0x458), not on the
     base geom a prop uses, so this is its own reader. */
  globalThis.__mpActorPos = function (zg) {
    try {
      var p = ptr(zg);
      if (p.isNull()) return null;
      return [worldF32(p, 0x458), worldF32(p, 0x45c), worldF32(p, 0x460)];
    } catch (e) { return null; }
  };
  /* Where a body actually is, read off the base geom the renderer uses. */
  globalThis.__mpBodyPos = function (bg) {
    try {
      var p = ptr(bg);
      if (p.isNull()) return null;
      return [p.add(0x24).readFloat(), p.add(0x28).readFloat(), p.add(0x2c).readFloat()];
    } catch (e) { return null; }
  };
  /* WHICH CHARACTER AM I? The player's own geom wears the character's PrimId (4779 = Hiro), the
     same number 0x5c4a90 hands out, so reading it is how this copy tells the others who it is. */
  globalThis.__mpMyPrim = function () {
    try {
      var g = tlU32(0x86382c, 0);
      var p = g ? tlU32(g, 0xa2c) : 0;
      if (!p) return 0;
      var bg = tlU32(ptr(p), 4);
      return bg ? (tlU32(ptr(bg), 0x68) >>> 0) : 0;
    } catch (e) { return 0; }
  };
  globalThis.__mpPlayerPos = function () { try { return worldPlayerPos(); } catch (e) { return null; } };
  /* Which prims this level carries as bodies, and the geom of each once the load has gone past. */
  /* Actors that could be a body, nearest the player first. Swept ONCE per level (it is hundreds
     of MB) and cached; the caller is the agent's own timer, never a frame. */
  /* Forget the sweep, so the next ask really looks again. Called when a body has died -- the
     only time a fresh scan can tell us anything new. */
  globalThis.__mpForgetActors = function () { mpActorCache = null; mpBorn = []; return true; };
  /* DRESS A BODY as a character: PrimId at geom+0x68 drives the drawn mesh, and 0x5c4a90 hands out
     the prim per character (Hiro = 4779). The author saw it work -- "the samurai using the ninjas body" --
     so this is the same write, done for her instead of by hand. Queued: it lands on the game
     thread with the beam. */
  globalThis.__mpDressBody = function (zg, prim) {
    if (!zg || !prim) return false;
    if (mpDressQueue.length > 8) return false;
    mpDressQueue.push({ zg: String(zg), prim: prim | 0 });
    return true;
  };
  /* ANIMATION ON A BODY. Queued like the others: these are engine calls and must land on the game
     thread. `what` is 'still' (stop animating itself), 'resume' (give it back) or 'clip' (play the
     body's own clip `idx`). What happened to each body is kept in mpAnimSaid so a console command
     can report it -- a queued call has no return value to hand back. */
  globalThis.__mpBodyAnim = function (zg, what, idx, loop) {
    if (!zg || !what) return false;
    if (mpAnimQueue.length > 16) return false;
    mpAnimQueue.push({ zg: String(zg), what: String(what), idx: idx | 0, loop: !!loop });
    return true;
  };
  globalThis.__mpBodyAnimSaid = function (zg) { return mpAnimSaid[String(zg)] || null; };
  /* CHANGE WHICH CHARACTER A BODY IS, so the MESH changes too.

     "when changing too another ninja it seems like the bones change but not the hiro model and
     texture too the selected ninja type" -- that is the documented limitation: a PrimId written to
     a geom that is already being drawn does not rebind the mesh (the prop work found the same, and
     it is why the level dresses the body instead of the runtime). The way round it is to take the
     body out of the world, write the new PrimId while nothing is drawing it, and put it back --
     all inside one frame on the game thread, so the worst case is a single-frame blink.
         slot 20 ZGEOM::Activate(bool)      geom+0x68 PrimId  */
  globalThis.__mpRedress = function (zg, prim) {
    if (!zg || !prim) return false;
    if (mpAnimQueue.length > 16) return false;
    mpAnimQueue.push({ zg: String(zg), what: 'redress', idx: prim | 0, loop: false });
    return true;
  };
  /* Whether new bodies should have their AI taken away. The agent reads it; `bodyanim calm off`
     clears it so the question "is m_bDisabled what hides the model?" can be answered by looking. */
  globalThis.__mpCalmWanted = 1;
  globalThis.__mpMissReport = function () {
    var out = [];
    for (var k in mpMiss) {
      var m = mpMiss[k];
      out.push({ body: k, calls: m.calls, refused: m.refused, worst: m.worst,
                 last: m.last.slice(0) });
    }
    return out;
  };
  /* Switch a body on or off: ZGEOM::Activate(bool), virtual slot 21. Queued, because the call
     itself must happen on the game thread. */
  globalThis.__mpShowBody = function (zg, on) {
    if (!zg) return false;
    if (mpActQueue.length > 8) return false;
    mpActQueue.push({ zg: String(zg), on: !!on });
    return true;
  };
  /* THE SWEEP, SPREAD OVER FRAMES. Walking up to 384 MB in one call is a visible stall -- "why
     does both games stop working after i load in the level for a moment" -- and this codebase
     already solved that shape for `world count`: a budget per frame instead of one synchronous
     pass. The walk advances a few MB each frame from the EndScene hook and the result appears when
     it finishes; callers just see an empty list until then, which they already handle. */
  var mpWalk = null;
  function mpActorStep(budget) {
    if (!mpWalk) return;
    var me = mpWalk.me;
    var spent = 0;
    while (mpWalk.i < mpWalk.ranges.length && spent < budget) {
      var r = mpWalk.ranges[mpWalk.i++];
      if (r.size > 0x4000000) continue;
      spent += r.size;
      var buf = null;
      try { buf = r.base.readByteArray(r.size & ~3); } catch (e) { continue; }
      if (!buf) continue;
      var u = new Uint32Array(buf);
      for (var k = 0; k < u.length; k++) {
        if (u[k] !== 0x78adf4) continue;
        var zg = r.base.add(k * 4);
        var bg = worldU32(zg, 0x4);
        if (!bg || worldU32(bg, 0x60) !== zg.toUInt32()) continue;
        var p = [worldF32(zg, 0x458), worldF32(zg, 0x45c), worldF32(zg, 0x460)];
        if (!isFinite(p[0]) || (p[0] === 0 && p[1] === 0 && p[2] === 0)) continue;
        var d = 0;
        for (var i2 = 0; i2 < 3; i2++) d += (p[i2] - me[i2]) * (p[i2] - me[i2]);
        if (d < 100) continue;
        mpWalk.out.push({ zg: zg.toString(), d: d });
        if (mpWalk.out.length >= mpWalk.enough) { mpWalk.i = mpWalk.ranges.length; break; }
      }
    }
    if (mpWalk.i >= mpWalk.ranges.length) {
      mpWalk.out.sort(function (a, b) { return a.d - b.d; });
      mpActorCache = mpWalk.out.map(function (o) { return o.zg; });
      mpActorSweptAt = Date.now();
      log('mp bodies: ' + mpActorCache.length + ' actor(s) available (swept ' +
          (spent / 0x100000).toFixed(0) + '+ MB over frames)');
      mpWalk = null;
    }
  }
  /* ACTORS FOR FREE, AS THE LEVEL BUILDS -- no memory sweep at all.

     "seems the start lag is related too runtime": the lag is the sweep. Walking up to 384 MB of
     process memory looking for objects whose vtable is ZFFActor's costs a second or two of heavy
     frames, and it ran at the worst possible moment.

     But every geom in a level passes through CalcCenSize (0x50cf10) while the level is built --
     this project's own geom-pool probe is built on that -- and a geom carries a pointer to its
     wrapper at +0x60. So watching that one function during the load collects every actor as the
     engine makes it, for the cost of a comparison per geom. No scan, nothing to schedule, and the
     list exists before anyone has joined.
     The handler is kept deliberately tiny: it runs for every geom in the level. */
  var mpBorn = [], mpBornAt = 0, mpSeenVt = {};
  try {
    Interceptor.attach(ptr(dcva(0x50cf10)), { onEnter: function () {
      try {
        var zg = this.context.ecx;
        if (zg.isNull()) return;
        var bg = zg.add(4).readU32();
        if (!bg) return;
        var vt = ptr(zg).readU32() >>> 0;
        /* ⚠ LEARN WHICH CLASSES ARE CHARACTERS HERE. With the samurai switched off and a tengu as
           the body, "actors 0" came back -- so a tengu's body is evidently NOT the ZFFActor class
           this was filtering for. Rather than guess the class, every distinct vtable that passes
           through here is named once via RTTI and logged, and anything whose name looks like a
           character is kept. */
        if (mpSeenVt[vt] === undefined) {
          var nm2 = null;
          try { nm2 = worldRtti(vt); } catch (e) { nm2 = null; }
          mpSeenVt[vt] = nm2 || '';
          if (nm2 && /actor|tengu|char|soldier|villager|animal|ninja/i.test(nm2)) {
            log('mp: level builds ' + nm2 + ' (vtable 0x' + vt.toString(16) + ')');
          }
        }
        var looksChar = (vt === 0x78adf4) ||
                        /actor|tengu|charobj|lnkobj/i.test(mpSeenVt[vt] || '');
        if (!looksChar) return;
        if (mpBorn.length < 64 && mpBorn.indexOf(zg.toString()) < 0) {
          mpBorn.push(zg.toString());
          mpBornAt = Date.now();
        }
      } catch (e) { }
    }});
  } catch (e) { log('mp actor watch failed: ' + e); }

  globalThis.__mpActors = function (want) {
    /* ONCE PER LEVEL. Two earlier versions of this test were both wrong in the same direction:
       `mpActorCache.length >= want` could never be satisfied by a level with fewer bodies than the
       caller asked for, and a 15-second expiry meant a fresh 384 MB scan every 15 seconds -- which
       is a hitch you can feel ("they randomly freeze"). The cache is now held until something
       actually changes it: a level reload, or a body that died (__mpForgetActors). */
    /* What the level handed us as it loaded beats anything a scan could find, and costs nothing. */
    if (mpBorn.length && Date.now() - mpBornAt > 500) {
      if (!mpActorCache) {
        /* VALIDATE: a second level load leaves the previous level's actors in the list, and those
           pointers are freed. A live one still has ZFFActor's vtable and a wrapper that points
           back at it, which is the same test the sweep used. */
        /* ⚠ DO NOT DROP THEM FOR BEING AT THE ORIGIN.

           Actors are caught as the level BUILDS, which is before the engine has placed them -- so
           every one reads 0,0,0 at that moment. The previous filter threw them all away for that
           and then cleared the list, so `actors 0` was reported forever and nothing was ever
           dressed or calmed: "samurai still has its ai".

           Liveness is the only thing worth testing here (ZFFActor vtable plus a wrapper that
           points back). Position is used to ORDER them -- nearest the player first, which is what
           the old sweep did -- and an actor still sitting at the origin simply sorts last. */
        var mePos = worldPlayerPos();
        var live = [];
        mpBorn.forEach(function (k) {
          try {
            var p2 = ptr(k);
            var vt2 = worldU32(p2, 0) >>> 0;
            if (vt2 !== 0x78adf4 && !/actor|tengu|charobj|lnkobj/i.test(mpSeenVt[vt2] || '')) return;
            if ((worldU32(p2, 4) >>> 0) === 0) return;
            var q = [worldF32(p2, 0x458), worldF32(p2, 0x45c), worldF32(p2, 0x460)];
            /* ⚠ ONLY ACTORS THE ENGINE HAS ACTUALLY PLACED.

               Keeping the unplaced ones was wrong in the other direction: the level builds
               character actors that are never positioned (the villager entities, which nothing
               instantiates -- they sit at the origin with no draw entry, prim 3801). Handing those
               over meant three phantoms were claimed, posed and steered at 0,0,0 while the real
               samurai was never claimed and so never calmed -- "still has samurai ai".

               An actor at the origin is not a body. If none of the captured ones is placed, this
               returns nothing and the memory sweep runs instead, which is what used to find the
               real body a few tens of units from the player. */
            if (!(q[0] || q[1] || q[2])) return;
            if (Math.abs(q[0]) < 1 && Math.abs(q[2]) < 1) return;
            var d = mePos ? Math.sqrt((q[0] - mePos[0]) * (q[0] - mePos[0]) +
                                      (q[2] - mePos[2]) * (q[2] - mePos[2])) : 0;
            live.push({ k: k, d: d });
          } catch (e) { }
        });
        live.sort(function (x, y) { return x.d - y.d; });
        mpActorCache = live.map(function (x) { return x.k; });
        if (!mpActorCache.length) {
          /* Nothing placed yet. Keep mpBorn (more actors are still being built) and let the
             caller fall through to the sweep, which searches by position rather than by birth. */
          mpActorCache = null;
          return [];
        }
        log('mp bodies: ' + mpActorCache.length + ' actor(s) caught as the level built -- no sweep');
      }
      return mpActorCache.slice(0, want || 4);
    }
    if (mpActorCache) return mpActorCache.slice(0, want || 4);
    var me = worldPlayerPos();
    if (!me) return [];
    if (mpWalk) return [];                    // a walk is already under way; it will finish
    mpWalk = { me: me, out: [], i: 0, enough: Math.max(4, (want || 1) + 2),
               ranges: Process.enumerateRanges('rw-') };
    return [];
  };
  /* WHERE an actor belongs. Not a queued teleport any more: the frame tick (mpSmoothTick) glides
     the body there, so the agent may call this as often as it likes -- every repeat just refreshes
     the destination, and nothing piles up. */
  globalThis.__mpBeam = function (zg, pos, snap, heading, speed) {
    if (!zg || !pos) return false;
    var k = String(zg);
    var t = mpTargets[k] || (mpTargets[k] = { tgt: [0, 0, 0], last: 0 });
    /* ⚠ MEASURE THE SPEED HERE, from the destinations themselves.
       The sender measures one and passes it, but the body driver was reading ~0 every frame --
       every gait sample logged "still", so the moveset was never written and the body could only
       ever walk. Destinations arrive 20x a second and carry the truth, so the gait no longer
       depends on anyone upstream getting it right; a sender value is used only when it is
       plausible and larger (it is smoothed, ours is instantaneous). */
    var nowB = Date.now();
    /* ⚠ MEASURE ONLY WHEN THE DESTINATION REALLY MOVED. This is called EVERY FRAME, not once per
       position packet, so most calls carry an unchanged target. Measuring those as "distance 0
       over 16ms" dragged the speed to zero while the player was still running -- the body was
       then classified as standing, the driver stopped issuing orders entirely, and it froze on
       the spot ("why do the other player stop moving after a little": 157 walk orders, then the
       same 157 forever). So: a real move updates the speed; standing still is decided by TIME
       since the last move, not by averaging in zeros. */
    if (t.prevTgt) {
      var dxB = pos[0] - t.prevTgt[0], dzB = pos[2] - t.prevTgt[2];
      var movedB = Math.sqrt(dxB * dxB + dzB * dzB);
      if (movedB > 0.5) {
        var dtB = (nowB - (t.moveAt || nowB)) / 1000;
        if (dtB > 0.005 && dtB < 2) {
          var inst = movedB / dtB;
          t.speed = (t.speed === undefined) ? inst : (t.speed * 0.4 + inst * 0.6);
        }
        t.prevTgt = [pos[0], pos[1], pos[2]];
        t.moveAt = nowB;
      } else if (t.moveAt && nowB - t.moveAt > 300) {
        t.speed = 0;                      // genuinely standing: no movement for 300ms
      }
    } else {
      t.prevTgt = [pos[0], pos[1], pos[2]];
      t.moveAt = nowB;
      if (typeof speed === 'number') t.speed = speed;
    }
    t.tgt[0] = pos[0]; t.tgt[1] = pos[1]; t.tgt[2] = pos[2];
    if (heading !== undefined && heading !== null) t.h = heading;
    t.at = nowB;
    /* A PARK IS NOT A WALK. Parking a spare body 1800 units sideways used to be instant only
       because it was farther than the snap threshold; once that went up to 4000 the body SLID all
       the way there and back, which is "their player position doesent seem too allways lign up"
       and a jittery shadow. Whoever parks a body says so explicitly now. */
    if (snap) t.snapNow = 1;
    return true;
  };
  /* Stop steering a body (it died, or its player left), so the smoother drops it. */
  globalThis.__mpUnbeam = function (zg) {
    if (!zg) return false;
    return delete mpTargets[String(zg)];
  };
  /* THE SOLDIER SCRIPT BEHIND A BODY, found by the script's own back-pointer.

     A body is a placed enemy, so an AI script drives it: it hunts the player, swings at him and
     picks its own animations. The proto symbols give the layout exactly (CPPScript::ZSoldier, and
     ZSamurai derives from it):

         +0x40  m_pBaseThis   ptr        <- points back at the actor it drives
         +0x44  m_bDisabled   bool       <- the whole script: goals, tasks, attacks
         +0x45  m_bCulled     bool
         +0x13c m_bCanAttack  bool       <- only the swing

     m_pBaseThis is what makes this safe without a retail address for anything: a candidate
     pointer is only accepted when the object it points at points BACK at this actor. Guessing a
     fixed field offset (the first attempt used actor+0x73c) is what made `bodypeace` unreliable.
  */
  var mpScriptOf = {}, mpGoalName = {};
  var mpModsSaved = {};
  function mpBodyScript(zg) {
    var k = String(zg);
    if (mpScriptOf[k] !== undefined) return mpScriptOf[k];
    mpScriptOf[k] = 0;
    var self = ptr(zg).toUInt32() >>> 0;
    for (var off = 4; off < 0x1200; off += 4) {
      var v = 0;
      try { v = worldU32(ptr(zg), off) >>> 0; } catch (e) { continue; }
      if (v < 0x10000) continue;
      var back = 0;
      try { back = worldU32(ptr(v), 0x40) >>> 0; } catch (e) { continue; }
      if (back !== self) continue;
      // it claims to drive this actor; a bool field reads 0 or 1, which is the second check
      var d = 2, c = 2;
      try { d = ptr(v).add(0x44).readU8(); c = ptr(v).add(0x45).readU8(); } catch (e) { continue; }
      if (d > 1 || c > 1) continue;
      mpScriptOf[k] = v;
      break;
    }
    return mpScriptOf[k];
  }
  /* A FUNCTION ON THE SCRIPT'S OWN VTABLE, by prototype slot.

     The actor's table is proven (ZFFActor 415 slots in both builds, ZFFPlayer 394, ZROOM 139) but
     a SCRIPT's is not, and ZTenguTalk is the standing warning that a table can differ (72 slots in
     the prototype, 36 in retail) -- so every cheap check is made before the call:

       * the class must be one of the ZSoldier-family scripts, since that is the chain the slots
         were read from (a village chicken's ZAnimal script has its own table entirely);
       * the vtable and the entry must both read;
       * the entry must point into executable memory.

     The first resolution of each slot is logged with its address, so a table that turns out to
     disagree leaves evidence instead of a bare crash. */
  var mpScFn = {}, mpScSaid = {};
  var MP_SC_FAMILY = /Tengu|Samurai|Soldier|Villager|Monk|Archer|Spearman|Boss|Ninja/;
  function mpScriptSlot(sc, slot, rett, argt) {
    var key = sc + ':' + slot;
    if (mpScFn[key] !== undefined) return mpScFn[key];
    mpScFn[key] = null;
    try {
      var nm = worldRtti(worldU32(ptr(sc), 0) >>> 0) || '?';
      if (!MP_SC_FAMILY.test(nm)) {
        if (!mpScSaid[nm]) {
          mpScSaid[nm] = 1;
          log('multiplayer: script class ' + nm + ' is not in the soldier family -- slot ' +
              slot + ' not called on it');
        }
        return null;
      }
      var fp = ptr(worldU32(ptr(sc), 0)).add(slot * 4).readPointer();
      var rng = Process.findRangeByAddress(fp);
      if (!rng || rng.protection.indexOf('x') < 0) {
        log('multiplayer: script ' + nm + ' slot ' + slot + ' -> ' + fp +
            ' is not executable -- not called');
        return null;
      }
      mpScFn[key] = new NativeFunction(fp, rett, argt, 'thiscall');
      if (!mpScSaid['slot' + slot]) {
        mpScSaid['slot' + slot] = 1;
        log('multiplayer: ' + nm + ' slot ' + slot + ' -> ' + fp + ' resolved');
      }
    } catch (e) {
      log('multiplayer: script slot ' + slot + ' could not be resolved: ' + e);
    }
    return mpScFn[key];
  }
  /* THE GAIT AND THE FACING, WRITTEN ON WHICHEVER TASK THE BODY IS ON.

     Plain field writes, no engine call, so this is safe from the frame tick -- but the offsets
     come from the task's RTTI name (MP_TASKS above), because the same offset means different
     things in the two tasks. A task class we do not know is left completely alone. */
  var mpGaitSaid = {};
  function mpTaskTune(k, gait, dirx, dirz) {
    try {
      var sc = mpBodyScript(k);
      var task = sc ? (worldU32(ptr(sc), 0xe8) >>> 0) : 0;
      if (!task) return null;
      var nm = mpGoalName[task];
      if (nm === undefined) {
        nm = '';
        try { nm = worldRtti(worldU32(ptr(task), 0) >>> 0) || ''; } catch (e) { }
        mpGoalName[task] = nm;
        log('multiplayer: the body move task at +0xe8 is ' + (nm || '(no RTTI)'));
      }
      var low = (nm || '').toLowerCase(), f = null, which = '';
      for (var cls in MP_TASKS) {
        if (low.indexOf(cls) >= 0) { f = MP_TASKS[cls]; which = cls; break; }
      }
      if (!f) return null;
      mpGaitStat.task = which;
      var tp = ptr(task);
      if (gait >= 0) {
        if (f.moveset !== undefined) tp.add(f.moveset).writeU32(gait);
        tp.add(f.rush).writeU8(gait === MS_WALK ? 0 : 1);
        /* FACING. On the wait task the end direction has to be switched ON to be used at all,
           which is the other half of "the other player doesent rotate ... with small turns". */
        var dof = (f.endDir !== undefined) ? f.endDir : f.dir;
        if (dof !== undefined) {
          tp.add(dof).writeFloat(dirx);
          tp.add(dof + 4).writeFloat(0.0);
          tp.add(dof + 8).writeFloat(dirz);
          if (f.useEndDir !== undefined) tp.add(f.useEndDir).writeU8(1);
        }
      }
      if (mpGaitSaid[k] !== gait) {
        mpGaitSaid[k] = gait;
        log('multiplayer: body ' + k + ' gait ' +
            (gait < 0 ? 'still'
                      : (gait === MS_WALK ? 'walk' : (gait === MS_RUN ? 'run' : 'sprint'))) +
            ' on ' + which);
      }
      return which;
    } catch (e) { return null; }
  }
  /* AND WHAT TO DO WHEN A PLAYER STOPS MOVING.

     "when other players stop moving their last animation frame gets stuck sometimes" -- nothing
     ever told the body it had arrived, so its move task stayed the active one with its locomotion
     clip held on the last frame.

     'goal' is the honest fix: StartIdleGoal() ends the move task the way the game itself does and
     the script then chooses its own idle. 'anim' is the fallback for a body whose script cannot be
     reached -- enable the idle animation (slot 358 SetDisableIdleAnimation(false)) and stop the
     clips that are running (slot 96 StopAllAnims), leaving the actor's own idle to fill the gap.
     Either way it is ONE call on the frame the player stops, not per-frame work. */
  function mpBodyIdle(k, zgp) {
    if (MP_IDLE_MODE === 'off') return;
    /* ⚠ WHAT "IDLE" MEANS DEPENDS ON THE BODY. StartIdleGoal (slot 26) is the honest way to end a
       move task, but each script implements its own idle: a ZWanderingTengu wanders, and a
       SOLDIER goes back to its post -- which, with our next move order dragging it forward again,
       is "the samurai walks back and forwards". So a soldier body stops by ANIMATION instead
       (idle animation on, running clips stopped), which ends the stride without giving the script
       anywhere to walk. `bodygait idle goal|anim|off` still overrides. */
    var mode = MP_IDLE_MODE;
    if (mode === 'goal') {
      var kind = '';
      try { kind = (globalThis.__mpActorKind ? globalThis.__mpActorKind(k) : '') || ''; }
      catch (e) { }
      if (/Soldier|Samurai|Archer|Spearman|Captain/i.test(kind)) {
        /* ⚠ 'off', not 'anim'. Stopping a soldier's clips leaves it frozen with no idle at all
           ("no animation standing still"). It is still being ordered to the player's position, so
           when the player stands still it simply arrives and plays its own idle -- the engine
           handles the end of a move better than we do. */
        mode = 'off';
        if (!mpGaitSaid['idlemode' + k]) {
          mpGaitSaid['idlemode' + k] = 1;
          log('multiplayer: body ' + k + ' is a ' + kind +
              ' -- stopping by animation, not StartIdleGoal (a soldier walks back to its post)');
        }
      }
    }
    mpGaitStat.idle++;
    try {
      if (mode === 'goal') {
        var sc = mpBodyScript(k);
        var f = sc ? mpScriptSlot(sc, MP_SC_IDLE, 'void', ['pointer']) : null;
        if (f) {
          f(ptr(sc));
          mpGaitStat.goal++;
          mpGaitStat.last = 'StartIdleGoal on ' + k;
          return;
        }
      }
      var vt = ptr(worldU32(zgp, 0));
      new NativeFunction(vt.add(358 * 4).readPointer(), 'void',
                         ['pointer', 'int'], 'thiscall')(zgp, 0);
      new NativeFunction(vt.add(96 * 4).readPointer(), 'void',
                         ['pointer', 'int'], 'thiscall')(zgp, 1);
      mpGaitStat.anim++;
      mpGaitStat.last = 'idle on + StopAllAnims on ' + k;
    } catch (e) {
      mpGaitStat.fail++;
      mpGaitStat.last = '' + e;
    }
  }
  /* Take the AI away from a body: no hunting, no swinging, and no animation of its own choosing.
     m_bDisabled stops the script updating at all, which is the whole of "remove enemy samurai
     agro and any default animation it has"; m_bCanAttack goes too, so a script that is re-enabled
     by its squad still does not swing. */
  /* WHAT KIND OF CHARACTER IS BEHIND THIS BODY?

     The level's own tree answers why this matters: her level carries AI!Allies!Npc_Villagers ->
     Villager_01/03/04/05, all active. A villager is a CHARACTER -- the engine poses and animates
     it -- with no combat AI, and it sits on the ALLIES side, which is also what would let enemies
     target it. That is the half of an actor we want without the half we do not.

     The script's own RTTI name is the honest answer (the console already reads class names this
     way for `world`), so the session can prefer a villager body over a samurai one, and leave a
     villager's script ALONE: it is the disabled soldier script that left a body stale and frozen,
     and a villager has no reason to be disabled in the first place. */
  /* WHICH ACTOR IS THE BODY: the one wearing the player mesh.

     The level dresses ONE tengu as Hiro (PrimId 4779) and leaves every other tengu as it was, so
     the mesh is the marker -- no guessing by class, no claiming a village chicken, and real
     tengus are never touched. Read straight off the geom, where the dressing put it. */
  /* EVERYTHING EXPENSIVE, DONE WHILE THE LEVEL IS STILL LOADING.

     "can we manage too make the game not sutter when another player joins? do all hooks needed
     before the level loads in while in loading screen" -- right, and all of it can: the body is in
     the level from the moment it loads, so nothing here needs a player.

     What used to happen at join time, each of which is a visible hitch:
       * the soldier-script lookup, which scans the actor's fields;
       * resolving the three clip names to indices (three engine calls);
       * patching the HUD stubs;
       * the first ActivateAnimSegment, which walks the clip table.
     Doing them during the load costs nothing anybody can see. */
  globalThis.__mpPrewarm = function (zg) {
    var done = [];
    try {
      var zp = ptr(zg);
      if (mpBodyScript(zg)) done.push('script');
      // the clip indices, cached in mpClipIdx for this body
      try { mpClipFor(String(zg), zp, 0); done.push('clips'); } catch (e) { }
      done.push('prompt');
      mpNoPrompt();
      if (!mpWarmed[String(zg)]) {
        mpWarmed[String(zg)] = 1;
        log('multiplayer: body ' + zg + ' warmed up during the load (' + done.join(', ') +
            ') -- joining should not hitch');
        /* AND LISTEN TO THE ENGINE FOR A MOMENT -- MP_AUTOWATCH.

           What a clip name looks like to this build is still unknown: every spelling we have
           tried answers 0, including the tengu's own /TenguWanderer/Walk, while the slots
           themselves are proven (384 -> 382 round-trips exactly). The engine knows, and it
           animates characters constantly, so the honest way to find out is to record a few of
           its own calls. Armed here because this runs on every level load, with no command to
           type into a build that may predate it. */
        if (MP_AUTOWATCH && globalThis.__mpAnimWatch) {
          try {
            globalThis.__mpAnimWatch(zg, true);
            setTimeout(function () {
              try { globalThis.__mpAnimWatch(zg, false); } catch (e) { }
            }, 20000);
          } catch (e) { }
        }
      }
      return true;
    } catch (e) { return false; }
  };
  var mpWarmed = {};
  globalThis.__mpActorPrim = function (zg) {
    try {
      var bg = worldU32(ptr(zg), 4) >>> 0;
      return bg ? (worldU32(ptr(bg), 0x68) >>> 0) : 0;
    } catch (e) { return 0; }
  };
  globalThis.__mpActorKind = function (zg) {
    try {
      var sc = mpBodyScript(zg);
      if (!sc) return null;
      var nm = worldRtti(worldU32(ptr(sc), 0) >>> 0);
      return nm || null;
    } catch (e) { return null; }
  };
  globalThis.__mpCalmBody = function (zg, on, hard) {
    var sc = mpBodyScript(zg);
    if (!sc) return null;
    var want = (on === undefined || on) ? 1 : 0;
    try {
      /* ⚠ m_bDisabled is NOT used by default any more. Switching the script off at all does stop
         the attacking -- but it also left "can only see a players shadown not the model", and
         giving the AI back brought the model straight back. The script is evidently what keeps the
         character POSED, so a disabled one collapses the skeleton: nothing to draw, still a
         shadow. `bodyanim calm hard` can still ask for it, for comparison.
         What is left is the narrow pair: no swinging, and it cannot be killed. Both are on the
         script found by its own back-pointer, which the first `bodypeace` guessed wrong. */
      if (hard) ptr(sc).add(0x44).writeU8(want);       // m_bDisabled, only when asked for
      ptr(sc).add(0x13c).writeU8(want ? 0 : 1);        // m_bCanAttack
      ptr(sc).add(0x119).writeU8(want ? 1 : 0);        // m_bInvulnerable: a body must not die
      /* BLIND IT INSTEAD OF SWITCHING IT OFF.

         m_Modifiers (0x8c..0xcc) turned out to be a perception/combat block: ranges interleaved
         with about fifteen switches, every one of them 1 on a live body --

             +0x98 = 2000, +0xa0 = 5000, +0xa4 = 200, +0x9c = 50     (ranges)
             +0x90/0x94/0xa8/0xac/0xbc/0xc0/0xc4/0xc8                (bytes reading 0 or 1)

         A soldier that cannot see cannot decide to come at you, and -- unlike m_bDisabled -- its
         script keeps running, so it still poses itself. The switches and the two long ranges go;
         the small floats (0.05, 0.9, 0.575) are left alone because a multiplier or a timestep of
         zero is how you divide by zero inside someone else's AI.
         The originals are kept so `bodyanim calm off` really does give the body back. */
      if (want) {
        if (mpModsSaved[sc] === undefined) {
          var keep = [];
          for (var so = 0x8c; so < 0xcc; so++) keep.push(ptr(sc).add(so).readU8());
          mpModsSaved[sc] = keep;
        }
        for (var zo = 0x8c; zo < 0xcc; zo++) {
          var cur = ptr(sc).add(zo).readU8();
          if (cur === 0 || cur === 1) ptr(sc).add(zo).writeU8(0);   // a switch
        }
        ptr(sc).add(0x98).writeFloat(0.0);             // the long sight range
        ptr(sc).add(0xa0).writeFloat(0.0);             // and the longer one
      } else if (mpModsSaved[sc]) {
        var old = mpModsSaved[sc];
        for (var ro = 0; ro < old.length; ro++) ptr(sc).add(0x8c + ro).writeU8(old[ro]);
      }
      /* AND THE FLAGS NEXT DOOR, for the log. m_Modifiers (SScriptModifiers, 0x8c..0xcc) is not in
         the struct dump, and one of those bytes is likely "does not look for a target" -- which is
         what is still missing ("it still wants too attack" is the swing; chasing is a goal). Bytes
         that read 0 or 1 are the candidates, and the body's own values are the evidence. */
      var mods = [];
      for (var mo = 0x8c; mo < 0xcc; mo++) {
        try { mods.push(ptr(sc).add(mo).readU8()); } catch (e) { mods.push(-1); }
      }
      return { script: '0x' + sc.toString(16), disabled: ptr(sc).add(0x44).readU8(),
               canAttack: ptr(sc).add(0x13c).readU8(),
               invulnerable: ptr(sc).add(0x119).readU8(),
               baseState: worldU32(ptr(sc), 0xcc), squad: worldU32(ptr(sc), 0xd0),
               goal: worldU32(ptr(sc), 0x74), mods: mods.join(' ') };
    } catch (e) { return null; }
  };
  /* Ask for a clip BY NAME on one body. Queued, because every engine call has to happen on the
     game's own thread -- the result lands in the log and in `bodyclip`'s next report. */
  /* LISTEN TO THE ENGINE'S OWN ANIMATION CALLS.

     The slots are confirmed (384 -> 382 round-trips exactly), but no name we invent resolves and
     GetAnimHeader does no validation, so the only honest source for the key format is the game
     itself. These attach to the addresses in the BODY's vtable, so whatever actor calls them --
     every tengu in the level walks -- is recorded with its own `this`, which also tells us
     whether our body is among them.

     Capped and self-detaching: these are per-frame functions and an uncapped log would drown the
     console and cost real time. */
  function hexOf(p, n) {
    var out = [];
    for (var i = 0; i < n; i++) {
      var v = p.add(i).readU8().toString(16);
      out.push(v.length < 2 ? '0' + v : v);
    }
    return out.join(' ');
  }
  var MP_AUTOWATCH = true;        // listen for ~20s when a body is first warmed up
  var mpWatch = { on: false, h: [], n: {} };
  globalThis.__mpAnimWatch = function (zg, want) {
    try {
      if (!want) {
        mpWatch.h.forEach(function (l) { try { l.detach(); } catch (e) { } });
        mpWatch.h = [];
        mpWatch.on = false;
        log('multiplayer: anim watch off');
        return { on: false };
      }
      if (mpWatch.on) return { on: true, already: true };
      var nz = ptr(zg);
      var vt = ptr(worldU32(nz, 0));
      var CAP = 12;
      mpWatch.n = { name: 0, hdr: 0, act: 0 };

      /* ⚠ WATCH_READS_ECX. These are __thiscall members: `this` is in ECX and args[0] is the
         first REAL argument. Reading args[0] as `this` is what produced "hdr=0x1" -- the 1 was
         the loop flag and the "this" was the header. */
      var whoOf = function (ctx) {
        try { return ctx.ecx; } catch (e) { return ptr(0); }
      };
      var classOf = function (p) {
        try { return worldRtti(worldU32(p, 0) >>> 0) || '?'; } catch (e) { return '?'; }
      };
      var offOf = function (who, hdr) {
        // slot 382 is GetAnimOffset(Animation::Header*) -- proven to round-trip with 384
        try {
          var vt2 = ptr(worldU32(who, 0));
          return new NativeFunction(vt2.add(382 * 4).readPointer(), 'uint',
                                    ['pointer', 'pointer'], 'thiscall')(who, hdr) >>> 0;
        } catch (e) { return -1; }
      };

      // 383: GetAnimOffset(const char*) -- the name lookup. The engine never called it in the
      // first capture; if that holds, names are not how clips are addressed at runtime.
      var pName = vt.add(383 * 4).readPointer();
      mpWatch.h.push(Interceptor.attach(pName, {
        onEnter: function (a) {
          this.who = whoOf(this.context);
          this.str = null;
          try { this.str = a[0].readAnsiString(); } catch (e) { }
        },
        onLeave: function (r) {
          if (mpWatch.n.name >= CAP) return;
          mpWatch.n.name++;
          log('anim watch: GetAnimOffset(' + JSON.stringify(this.str) + ') on ' +
              classOf(this.who) + ' ' + this.who + ' -> ' + (r.toUInt32() >>> 0));
        }
      }));

      // 384: GetAnimHeader(offset)
      var pHdr = vt.add(384 * 4).readPointer();
      mpWatch.h.push(Interceptor.attach(pHdr, {
        onEnter: function (a) { this.who = whoOf(this.context); this.off = a[0].toUInt32() >>> 0; },
        onLeave: function (r) {
          if (mpWatch.n.hdr >= CAP) return;
          mpWatch.n.hdr++;
          log('anim watch: GetAnimHeader(off=' + this.off + ') on ' + classOf(this.who) +
              ' -> ' + r);
        }
      }));

      // 100: ActivateAnimSegment(Header*, loop, ...) -- what actually plays, and the only one the
      // engine was seen to use. The header is mapped back to an offset so the clip can be named
      // by number and replayed on our body.
      var pAct = vt.add(100 * 4).readPointer();
      mpWatch.h.push(Interceptor.attach(pAct, {
        onEnter: function (a) {
          if (mpWatch.n.act >= CAP) return;
          mpWatch.n.act++;
          var who = whoOf(this.context), hdr = a[0];
          var off = offOf(who, hdr);
          var bytes = '';
          try { bytes = hdr.readByteArray(16) ? hexOf(hdr, 16) : ''; } catch (e) { }
          log('anim watch: play on ' + classOf(who) + ' ' + who + '  hdr=' + hdr +
              ' off=' + off + ' loop=' + a[1].toInt32() + (bytes ? ('  [' + bytes + ']') : ''));
        }
      }));

      mpWatch.on = true;
      log('multiplayer: anim watch ON -- slots 383/384/100 of ' + zg +
          ' (first ' + CAP + ' calls each)');
      return { on: true };
    } catch (e) {
      log('multiplayer: anim watch failed: ' + e);
      return { on: false, err: '' + e };
    }
  };
  globalThis.__mpClipProbe = function (zg, name) {
    mpAnimQueue.push({ zg: String(zg), what: 'clipprobe', name: String(name),
                       idx: 0, loop: false });
    return { queued: true, said: mpAnimSaid[String(zg)] || null };
  };
  globalThis.__mpClipByName = function (zg, name, loop) {
    mpAnimQueue.push({ zg: String(zg), what: 'clipname', name: String(name),
                       idx: 0, loop: loop === undefined ? true : !!loop });
    return { queued: true, said: mpAnimSaid[String(zg)] || null };
  };
  globalThis.__mpWantPrims = function (prims) {
    mpWantPrim = {};
    (prims || []).forEach(function (p) { if (p) mpWantPrim[p | 0] = 1; });
    return Object.keys(mpWantPrim).length;
  };
  /* The slot-th geom drawing that prim, so several players can wear the same prop type. */
  globalThis.__mpGeom = function (prim, slot) {
    var list = mpPrimBg[prim | 0];
    if (!list || !list.length) return null;
    return list[(slot | 0) % list.length] || null;
  };
  /* The prims with the most props behind them: [[prim, count], ...], biggest first. */
  globalThis.__mpCensus = function (n, minH, maxH) {
    // With a height range, only prims whose own bbox is that tall are returned -- a body wants
    // something man-sized, and a level's most numerous prims are grass and scatter.
    var rows = [];
    for (var p in mpPrimSeen) {
      var prim = p | 0, h = 0, w = 0;
      try {
        var ph = tlU32(0x8b2798 + prim * 4, 0);     // PrimTable[id]; words 8..13 = bbox min/max
        if (ph) {
          var bb = [];
          for (var q = 0; q < 6; q++) bb.push(tlF32(ph, 0x20 + q * 4));
          if (isFinite(bb[1]) && isFinite(bb[4])) h = Math.round(bb[4] - bb[1]);
          if (isFinite(bb[0]) && isFinite(bb[3])) w = Math.round(bb[3] - bb[0]);
        }
      } catch (e) { }
      if (minH && (h < minH || (maxH && h > maxH))) continue;
      rows.push([prim, mpPrimSeen[p], h, w]);
    }
    rows.sort(function (a, b) { return b[1] - a[1]; });
    return rows.slice(0, n || 12);
  };
  globalThis.__mpGeomCount = function (prim) {
    var list = mpPrimBg[prim | 0];
    return list ? list.length : 0;
  };

  /* ⚠ SAY WHICH BUILD THIS IS. A console change needs the GAME restarted (the script is injected
     at process start), and three rounds in a row were spent on commands that "did not exist"
     because the copy on screen predated the edit. The count of COMMANDS is a free fingerprint:
     it changes whenever one is added, and both the log and the panel show it. */
  log('DevConsole ready (internal overlay) — C open, ESC close · ' + COMMANDS.length +
      ' commands');
})();
