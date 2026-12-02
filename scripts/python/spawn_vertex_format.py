"""Live capture of the ACTUAL D3D9 vertex declaration bound when drawing Futo's hammer (or any V40
static-prop mesh), to definitively resolve what the "unknown" bytes at offsets 12-20 and 28-40 of the
40-byte vertex record represent (normal? vertex color? tangent?) instead of guessing from raw bytes.

Hooks (standard D3D9 vtable, same convention already proven in this project -- SetStreamSource=100,
SetIndices=104, SetTexture=65, DrawIndexedPrimitive=82, EndScene=42):
  CreateVertexDeclaration=86  -> capture the D3DVERTEXELEMENT9 array (Stream,Offset,Type,Method,Usage,
                                  UsageIndex per 8-byte element) at CREATION time, keyed by the
                                  resulting IDirect3DVertexDeclaration9* once returned.
  SetVertexDeclaration=87     -> track which declaration is CURRENTLY bound.
  SetFVF=89 / GetFVF=90       -> fallback in case this draw uses legacy FVF instead of a declaration.
  DrawIndexedPrimitive=82     -> when a draw's (nv,pc) matches a signature we're waiting for (given via
                                  the trigger file), log the bound declaration's decoded elements.

Commands (written into cmd.txt, one line):
   watch <nv> <pc>   log the vertex format for the next draw matching this (vertcount,primcount)
   list              dump top draw signatures seen this session (nv,pc,tex) so you can find the hammer
   quit
"""
import frida, time, os

GAME = r"f:/SteamLibrary/steamapps/common/mini claude/apps/python/magic mod launcher/dev/ModdedGame/ninja.exe"
CWD  = r"f:/SteamLibrary/steamapps/common/mini claude/apps/python/magic mod launcher/dev/ModdedGame"
BASE = r"%USERPROFILE%\AppData\Local\Temp\claude\f--SteamLibrary-steamapps-common-mini-claude\live"
TRIG = os.path.join(BASE, "vf_cmd.txt")
OUT  = os.path.join(BASE, "vf_out.txt")

JS = r"""
'use strict';
var PS=Process.pointerSize, device=null, hookedCreate=false;
var curTex=ptr(0), curDecl=ptr(0), curFVF=0, declElems={}, curStride=0;
var wantWatch=null, seen={};

var USAGE = ['POSITION','BLENDWEIGHT','BLENDINDICES','NORMAL','PSIZE','TEXCOORD','TANGENT','BINORMAL',
             'TESSFACTOR','POSITIONT','COLOR','FOG','DEPTH','SAMPLE'];
var TYPE = ['FLOAT1','FLOAT2','FLOAT3','FLOAT4','D3DCOLOR','UBYTE4','SHORT2','SHORT4','UBYTE4N',
            'SHORT2N','SHORT4N','USHORT2N','USHORT4N','UDEC3','DEC3N','FLOAT16_2','FLOAT16_4','UNUSED'];

function decodeElems(ptr0){
  var out=[]; var p=ptr0;
  for(var i=0;i<32;i++){
    var stream=p.readU16(); var offset=p.add(2).readU16();
    var type=p.add(4).readU8(); var method=p.add(5).readU8();
    var usage=p.add(6).readU8(); var usageIndex=p.add(7).readU8();
    if(stream===0xFF) break;   // D3DDECL_END sentinel is {0xFF,0,UNUSED,0,0,0} -- stream byte 0xFF, NOT 0xFFFF
    out.push({stream:stream, offset:offset, type:TYPE[type]||type, usage:USAGE[usage]||usage, usageIndex:usageIndex});
    p=p.add(8);
  }
  return out;
}

function hookEndScene(dev){ if(device) return; device=dev; var vt=dev.readPointer();
  Interceptor.attach(vt.add(100*PS).readPointer(), { onEnter:function(a){
    if(a[1].toInt32()===0) curStride=a[4].toInt32(); }});
  Interceptor.attach(vt.add(65*PS).readPointer(), { onEnter:function(a){ if(a[1].toInt32()===0) curTex=a[2]; }});

  // CreateVertexDeclaration(this, pVertexElements, ppDecl) -> stdcall(this,ptr,ptr)
  Interceptor.attach(vt.add(86*PS).readPointer(), { onEnter:function(a){ this.elemsPtr=a[1]; this.ppDecl=a[2]; },
    onLeave:function(ret){ try{ if(ret.toInt32()===0){ var decl=this.ppDecl.readPointer();
      declElems[decl.toString()]=decodeElems(this.elemsPtr); } }catch(e){ send('createdecl err '+e); } } });

  // SetVertexDeclaration(this, pDecl)
  Interceptor.attach(vt.add(87*PS).readPointer(), { onEnter:function(a){ curDecl=a[1]; }});
  // SetFVF(this, FVF)
  Interceptor.attach(vt.add(89*PS).readPointer(), { onEnter:function(a){ curFVF=a[1].toInt32(); curDecl=ptr(0); }});

  Interceptor.attach(vt.add(82*PS).readPointer(), { onEnter:function(a){
    var nv=a[4].toInt32(), pc=a[6].toInt32();
    var key=nv+','+pc+',stride='+curStride; seen[key]=(seen[key]||0)+1;
    if(wantWatch && nv===wantWatch.nv && pc===wantWatch.pc && (wantWatch.stride==null || curStride===wantWatch.stride)){
      var declKey=curDecl.toString();
      var elems=declElems[declKey];
      send('MATCH nv='+nv+' pc='+pc+' stride='+curStride+' tex='+curTex.toString()+' declPtr='+declKey+' fvf=0x'+curFVF.toString(16));
      if(elems) send('  elements: '+JSON.stringify(elems));
      else send('  (no captured declaration for this pointer -- likely legacy FVF path, fvf=0x'+curFVF.toString(16)+')');
      wantWatch=null;
    }
  }});
  send('device hooked (spawn) - vertex-format hooks live');
}

function tryCreate(){ if(hookedCreate) return; var d9=Process.findModuleByName('d3d9.dll'); if(!d9) return;
  var c9=d9.findExportByName('Direct3DCreate9'); if(!c9) return; hookedCreate=true;
  Interceptor.attach(c9,{ onLeave:function(ret){ if(ret.isNull())return; var cdev=ret.readPointer().add(16*PS).readPointer();
    Interceptor.attach(cdev,{ onEnter:function(a){ this.pp=a[6]; }, onLeave:function(){ try{ var d=this.pp.readPointer(); if(!d.isNull()) hookEndScene(d);}catch(e){} }}); }}); }
var iv=setInterval(tryCreate,50); setTimeout(function(){clearInterval(iv);},30000);

rpc.exports.watch=function(nv,pc,stride){ wantWatch={nv:nv,pc:pc,stride:(stride==null?null:stride)}; return 1; };
rpc.exports.top=function(){ var arr=Object.keys(seen).map(function(k){return [k,seen[k]];}); arr.sort(function(a,b){return b[1]-a[1];}); return arr.slice(0,60); };
send('spawn_vertex_format loaded');
"""


def main():
    os.makedirs(BASE, exist_ok=True)
    open(TRIG, "w").close()
    out = open(OUT, "w", encoding="utf-8")
    def log(m):
        out.write(str(m) + "\n"); out.flush(); print(m, flush=True)

    pid = frida.spawn([GAME], cwd=CWD)
    s = frida.attach(pid)
    sc = s.create_script(JS)
    def on_msg(m, data):
        if m.get("type") != "send":
            log("  " + str(m)); return
        log(str(m.get("payload")))
    sc.on("message", on_msg)
    sc.load(); frida.resume(pid)
    api = sc.exports_sync if hasattr(sc, "exports_sync") else sc.exports
    log("spawned + armed. Load the level, get Futo's hammer on screen. Commands via vf_cmd.txt:")
    log("  list              -- see draw signatures (nv,pc) to find the hammer's")
    log("  watch <nv> <pc>   -- capture the vertex format for the next matching draw")

    last = ""; t0 = time.time()
    while time.time() - t0 < 2400:
        try: cmd = open(TRIG, encoding="utf-8").read().strip()
        except Exception: cmd = ""
        if cmd and cmd != last:
            last = cmd; p = cmd.split()
            if p[0] == "quit": break
            elif p[0] == "list":
                for k, c in api.top(): log(f"   {k} x{c}")
            elif p[0] == "watch" and len(p) > 2:
                stride = int(p[3]) if len(p) > 3 else None
                api.watch(int(p[1]), int(p[2]), stride); log(f"watching for nv={p[1]} pc={p[2]} stride={stride}")
        time.sleep(0.3)
    try: s.detach()
    except Exception: pass
    out.close()


if __name__ == "__main__":
    main()
