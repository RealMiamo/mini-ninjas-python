"""Decode named textures from a C01 .TEX to PNG (DXT1/DXT5 -> RGBA) so we can view characters.
Usage: python Tools/tex_to_png.py <substring>   (e.g. "Master" or "Samurai")"""
import sys, os, struct, zlib
sys.path.insert(0, os.path.dirname(__file__))
from tex_parser import TexReader

TEX = r"f:/SteamLibrary/steamapps/common/mini claude/archive/Temp/c01/C01_NinjaVillage_Main.TEX"
OUTD = r"%USERPROFILE%\AppData\Local\Temp\claude\f--SteamLibrary-steamapps-common-mini-claude\965b2846-1812-4cbf-9d37-fa2a917c9622\scratchpad\tex"
sub = sys.argv[1] if len(sys.argv)>1 else "Master"

def c565(c):
    r=(c>>11)&31; g=(c>>5)&63; b=c&31
    return (r<<3|r>>2, g<<2|g>>4, b<<3|b>>2)
def dxt_decode(data,w,h,dxt5):
    out=bytearray(w*h*4); bpb=16 if dxt5 else 8; bx=(w+3)//4
    for by in range((h+3)//4):
        for bxi in range(bx):
            o=(by*bx+bxi)*bpb
            if o+bpb>len(data): break
            if dxt5:
                a0,a1=data[o],data[o+1]; abits=int.from_bytes(data[o+2:o+8],'little'); co=o+8
            else: co=o
            c0,c1=struct.unpack_from('<HH',data,co); bits=struct.unpack_from('<I',data,co+4)[0]
            col=[c565(c0),c565(c1)]
            if c0>c1 or dxt5:
                col.append(tuple((2*col[0][i]+col[1][i])//3 for i in range(3)))
                col.append(tuple((col[0][i]+2*col[1][i])//3 for i in range(3)))
            else:
                col.append(tuple((col[0][i]+col[1][i])//2 for i in range(3))); col.append((0,0,0))
            for py in range(4):
                for px in range(4):
                    x=bxi*4+px; y=by*4+py
                    if x>=w or y>=h: continue
                    ci=(bits>>(2*(py*4+px)))&3; r,g,b=col[ci]
                    a=255
                    if dxt5:
                        ac=(abits>>(3*(py*4+px)))&7
                        if a0>a1: a=[a0,a1,(6*a0+1*a1)//7,(5*a0+2*a1)//7,(4*a0+3*a1)//7,(3*a0+4*a1)//7,(2*a0+5*a1)//7,(1*a0+6*a1)//7][ac]
                        else: a=[a0,a1,(4*a0+a1)//5,(3*a0+2*a1)//5,(2*a0+3*a1)//5,(a0+4*a1)//5,0,255][ac]
                    p=(y*w+x)*4; out[p:p+4]=bytes((r,g,b,a))
    return out
def write_png(path,w,h,rgba):
    def chunk(t,d): return struct.pack('>I',len(d))+t+d+struct.pack('>I',zlib.crc32(t+d)&0xffffffff)
    raw=bytearray()
    for y in range(h): raw.append(0); raw+=rgba[y*w*4:(y+1)*w*4]
    png=b'\x89PNG\r\n\x1a\n'+chunk(b'IHDR',struct.pack('>IIBBBBB',w,h,8,6,0,0,0))+chunk(b'IDAT',zlib.compress(bytes(raw),6))+chunk(b'IEND',b'')
    open(path,'wb').write(png)

os.makedirs(OUTD,exist_ok=True)
t=TexReader.from_file(TEX); ents=t.entries()
done=set()
for e in ents:
    if sub.lower() not in e['nm'].lower(): continue
    key=e['nm']+f"_{e['w']}x{e['h']}"
    if key in done: continue
    done.add(key)
    px=t.d[e['ps']:e['ps']+e['pb']]   # raw DXT pixel bytes (mip 0 first)
    rgba=dxt_decode(px,e['w'],e['h'],e['fc']=='DXT5')
    safe=e['nm'].replace('/','_')+f"_{e['w']}x{e['h']}.png"
    write_png(os.path.join(OUTD,safe),e['w'],e['h'],rgba)
    print("wrote",safe)
print("done ->",OUTD)
