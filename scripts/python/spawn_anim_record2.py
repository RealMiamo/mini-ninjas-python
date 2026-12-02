"""Record BOTH of Hiro's bone palettes per frame: the game draws his lower body (nv=700) and upper
body (nv=834) as SEPARATE draws with DIFFERENT palettes. Capturing only one skinned half the model
wrong. This grabs both (via GetVertexShaderConstantF inside each exact draw) into two aligned streams.
Triggers via tp_cmd.txt: 'rec <n>' / 'save' (-> anim_body.bin + anim_upper.bin + json) / 'stat'."""
import frida, time, os, json

GAME = r"f:/SteamLibrary/steamapps/common/mini claude/apps/python/magic mod launcher/dev/ModdedGame/ninja.exe"
CWD  = r"f:/SteamLibrary/steamapps/common/mini claude/apps/python/magic mod launcher/dev/ModdedGame"
SC   = r"%USERPROFILE%\AppData\Local\Temp\claude\f--SteamLibrary-steamapps-common-mini-claude\965b2846-1812-4cbf-9d37-fa2a917c9622\scratchpad"
TRIG = os.path.join(SC, "tp_cmd.txt")

JS = r"""
'use strict';
var device=null, hookedCreate=false, GetVSC=null, cbuf=null, palCount=192;
var recording=0, wantFrames=0;
var framesB=[], framesU=[];         // body (nv700) + upper (nv834) palette streams
var gotB=false, gotU=false, curB=null, curU=null, warned=false;
function hookDevice(dev){ if(device) return; device=dev; var vt=dev.readPointer();
  cbuf=Memory.alloc(palCount*16);
  GetVSC=new NativeFunction(vt.add(0x17c).readPointer(),'int',['pointer','uint','pointer','uint'],'stdcall');
  Interceptor.attach(vt.add(0x148).readPointer(), { onEnter:function(a){   // DrawIndexedPrimitive
    if(!recording) return;
    var nv=a[4].toInt32(), pc=a[6].toInt32();
    var isB=(nv===700&&pc===782), isU=(nv===834&&pc===981);
    if(!isB && !isU) return;
    if((isB&&gotB)||(isU&&gotU)) return;
    try{
      if(GetVSC(device,0,cbuf,palCount)!==0){ if(!warned){warned=true; send('GetVSC failed');} return; }
      var buf=cbuf.readByteArray(palCount*16);
      if(isB){ curB=buf; gotB=true; } else { curU=buf; gotU=true; }
    }catch(e){}
  }});
  Interceptor.attach(vt.add(0xa8).readPointer(), { onEnter:function(){   // EndScene = frame boundary
    if(recording && gotB && gotU){                                       // only keep frames where we got BOTH
      framesB.push(curB); framesU.push(curU);
      if(framesB.length>=wantFrames){ recording=0; send('REC done: '+framesB.length+' frames (body+upper)'); }
    }
    gotB=false; gotU=false; curB=null; curU=null;
  }});
  send('device hooked (dual-palette recorder armed)'); }
function tryHookCreate(){ if(hookedCreate) return; var m=Process.findModuleByName('d3d9.dll'); if(!m) return;
  var c9=m.findExportByName('Direct3DCreate9'); if(!c9) return; hookedCreate=true;
  Interceptor.attach(c9,{ onLeave:function(ret){ if(ret.isNull())return; var iv=ret.readPointer(); var cd=iv.add(0x40).readPointer();
    Interceptor.attach(cd,{ onEnter:function(){ this.pp=this.context.esp.add(0x1c).readPointer(); }, onLeave:function(){ try{ var d=this.pp.readPointer(); if(!d.isNull()) hookDevice(d); }catch(e){} }}); }}); }
var iv=setInterval(tryHookCreate,50); setTimeout(function(){clearInterval(iv);},20000);
rpc.exports.rec=function(n){ framesB=[]; framesU=[]; wantFrames=n; recording=1; return 'recording '+n; };
rpc.exports.stat=function(){ return framesB.length+' frames (both), recording='+recording; };
rpc.exports.grabb=function(i){ return framesB[i]; };
rpc.exports.grabu=function(i){ return framesU[i]; };
rpc.exports.count=function(){ return [framesB.length, palCount]; };
send('dual recorder loaded');
"""

def main():
    open(TRIG, "w").close()
    pid = frida.spawn([GAME], cwd=CWD); s = frida.attach(pid); sc = s.create_script(JS)
    sc.on("message", lambda m, d: print(m.get("payload") if m.get("type") == "send" else m, flush=True))
    sc.load(); frida.resume(pid)
    api = sc.exports_sync if hasattr(sc, "exports_sync") else sc.exports
    print(">>> load C01. Triggers: 'rec <n>', 'save', 'stat'.", flush=True)
    alive = {"v": True}; s.on("detached", lambda *a: alive.update(v=False))
    for _ in range(6000):
        if not alive["v"]: break
        time.sleep(0.4)
        try:
            txt = open(TRIG).read().strip()
            if txt.startswith("rec "):
                open(TRIG, "w").close(); print("REC:", api.rec(int(txt.split()[1])), flush=True)
            elif txt == "stat":
                open(TRIG, "w").close(); print("STAT:", api.stat(), flush=True)
            elif txt == "save":
                open(TRIG, "w").close()
                n, palc = api.count()
                with open(os.path.join(SC, "anim_body.bin"), "wb") as f:
                    for k in range(n): f.write(bytes(api.grabb(k)))
                with open(os.path.join(SC, "anim_upper.bin"), "wb") as f:
                    for k in range(n): f.write(bytes(api.grabu(k)))
                json.dump({"frames": n, "regs": palc, "bytes_per_frame": palc*16},
                          open(os.path.join(SC, "anim_dual.json"), "w"))
                print(f"SAVE: {n} frames x2 palettes -> anim_body.bin + anim_upper.bin", flush=True)
        except Exception as e:
            print("err", e, flush=True)
    try: s.detach()
    except Exception: pass

if __name__ == "__main__":
    main()
