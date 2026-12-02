"""Robust TEX -> PNG: raw 1TXD scan (doesn't drop entries like tex_parser's strict validator) + correct
mip0 offset. Pixel region = [ps:ps+pb]; layout = [H-byte header][mip0 largest]...[smallest]; H = pb - full_mipchain.
Usage: python Tools/tex_extract.py <TEXpath> <name-substring>"""
import sys, os, struct
sys.path.insert(0, os.path.dirname(__file__))
import tex_to_png as T

def tot_dxt(w,h,b):
    t=0
    while w>0 or h>0: t+=max(1,(max(1,w)+3)//4)*max(1,(max(1,h)+3)//4)*b; w//=2; h//=2
    return t

def entries_raw(data):
    MAG=b'1TXD1TXD'; pos=0; out=[]
    while True:
        i=data.find(MAG,pos)
        if i<0: break
        pos=i+8
        if i<4: continue
        try:
            esz=struct.unpack_from('<I',data,i-4)[0]
            wh,m=struct.unpack_from('<II',data,i+12); w,h=wh&0xffff,wh>>16
            if not(w and h and (w&(w-1))==0 and (h&(h-1))==0 and w<=4096 and h<=4096): continue
            nu=data.index(b'\0',i+32); nm=data[i+32:nu].decode('latin-1','replace')
        except: continue
        ps=nu+1; pb=esz-(ps-(i-4))
        if pb<=0: continue
        H=4                                 # single u32 = mip0 byte size; pixels start right after
        avail=pb-H                          # bytes of actual pixel data
        # detect DXT1 vs DXT5 by matching the m-level mip chain size
        def chain(bpb,levels):
            t=0; ww,hh=w,h
            for _ in range(levels): t+=max(1,(ww+3)//4)*max(1,(hh+3)//4)*bpb; ww=max(1,ww//2); hh=max(1,hh//2)
            return t
        c1,c5=chain(8,max(1,m)),chain(16,max(1,m))
        if abs(avail-c1)<=64: bpb,fc=8,'DXT1'
        elif abs(avail-c5)<=64: bpb,fc=16,'DXT5'
        else: continue
        out.append({'nm':nm,'w':w,'h':h,'fc':fc,'ps':ps,'pb':pb,'H':H,'bpb':bpb})
    return out

def main():
    tex=sys.argv[1]; sub=sys.argv[2]
    data=open(tex,'rb').read()
    ents=entries_raw(data)
    os.makedirs(T.OUTD,exist_ok=True)
    hits=[e for e in ents if sub.lower() in e['nm'].lower()]
    seen=set()
    for e in hits:
        key=(e['nm'],e['w'],e['h'])
        if key in seen: continue
        seen.add(key)
        w,h=e['h'],e['w']; ls0=max(1,(w+3)//4)*max(1,(h+3)//4)*e['bpb']   # dims stored TRANSPOSED -> swap (square unaffected)
        start=e['ps']+e['H']
        px=data[start:start+ls0]
        rgba=T.dxt_decode(px,w,h,e['fc']=='DXT5')
        safe=e['nm'].replace('/','_')+f"_{w}x{h}.png"
        T.write_png(os.path.join(T.OUTD,safe),w,h,rgba)
        print(f"wrote {safe}  ({e['fc']} H={e['H']})")
    print("-> ",T.OUTD)

if __name__=='__main__': main()
