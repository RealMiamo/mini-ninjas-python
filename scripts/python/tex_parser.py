#!/usr/bin/env python3
"""TEX parser: 1TXD1TXD container. DXT1/5 textures. Exports .dds (std)."""
import argparse, struct, os, sys, zipfile

MAGIC = b'1TXD1TXD'
def is_pot(n): return n>0 and (n&(n-1))==0
def tot_dxt(w,h,b): 
    t=0
    while w>0 or h>0: t += max(1,(max(1,w)+3)//4)*max(1,(max(1,h)+3)//4)*b; w//=2; h//=2
    return t
def dds_hdr(w,h,mips,fcc,ls):
    fl = 0x1|0x2|0x4|0x1000|0x20000|0x80000
    cp = 0x8|0x400000|0x1000
    return (b'DDS '+struct.pack('<IIIIIII',124,fl,h,w,ls,0,mips) + b'\0'*44 +
            struct.pack('<II',32,4)+fcc.encode()+b'\0'*20 + struct.pack('<I',cp)+b'\0'*16)

class TexReader:
    def __init__(self, d: bytes): self.d=d; self.sz=len(d)
    @classmethod
    def from_file(cls,p): 
        with open(p,'rb') as f: return cls(f.read())
    @classmethod
    def from_zip(cls,zp):
        with zipfile.ZipFile(zp,'r') as z:
            n=next((x for x in z.namelist() if x.upper().endswith('.TEX')),None)
            return cls(z.read(n) if n else b'')
    def entries(self):
        pos=0; out=[]
        while True:
            i = self.d.find(MAGIC, pos)
            if i<0: break
            pos=i+8
            if i<4: continue
            esz=struct.unpack_from('<I',self.d,i-4)[0]
            if esz<40 or esz>32*1024*1024: continue
            wh,m=struct.unpack_from('<II',self.d,i+12)
            w,h=wh&0xffff, wh>>16
            if not (is_pot(w) and is_pot(h) and 1<=w<=4096): continue
            try: nu=self.d.index(b'\0',i+32); nm=self.d[i+32:nu].decode('latin-1',errors='replace')
            except: continue
            ps=nu+1; pb=esz-(ps-(i-4))
            if pb<=0: continue
            e1,e5 = tot_dxt(w,h,8),tot_dxt(w,h,16)
            if abs(pb-e1)<=64: bp,fc=8,'DXT1'
            elif abs(pb-e5)<=64: bp,fc=16,'DXT5'
            else: continue
            if m<1: m = max(1, int(max(w,h)).bit_length())
            out.append({'off':i,'esz':esz,'var':struct.unpack_from('<I',self.d,i+8)[0],'w':w,'h':h,'m':m,'nm':nm,'ps':ps,'pb':pb,'fc':fc})
        return out
    def get(self, sub):
        for e in self.entries():
            if sub.lower() in e['nm'].lower(): return e
        return None
    def save_dds(self, e, od):
        os.makedirs(od, exist_ok=True)
        safe = e['nm'].replace('/','_').replace('\\','_') + '.dds'
        p = os.path.join(od, safe)
        ls = max(1,(e['w']+3)//4)*max(1,(e['h']+3)//4)*(8 if e['fc']=='DXT1' else 16)
        with open(p,'wb') as f: f.write(dds_hdr(e['w'],e['h'],e['m'],e['fc'],ls)); f.write(self.d[e['ps']:e['ps']+e['pb']])
        return p

def main():
    ap=argparse.ArgumentParser()
    ap.add_argument('path')
    ap.add_argument('--find')
    ap.add_argument('--extract')
    ap.add_argument('--out', default='out_tex')
    ap.add_argument('--limit', type=int, default=8)
    a=ap.parse_args()
    tr = TexReader.from_zip(a.path) if a.path.lower().endswith('.zip') else TexReader.from_file(a.path)
    print(f"TEX {a.path} sz={tr.sz:,}")
    if a.find or a.extract:
        k = a.find or a.extract
        e=tr.get(k)
        if not e: print("no"); return
        print(f"{e['nm']} {e['w']}x{e['h']} m={e['m']} {e['fc']} v={e['var']}")
        if a.extract:
            print("dds:", tr.save_dds(e, a.out))
        return
    for i,e in enumerate(tr.entries()[:a.limit]):
        print(f"{i:2d} {e['fc']} {e['w']:4}x{e['h']:<4} m={e['m']:<2} {e['nm'][:48]}")
    print(f"... use --find 'name' or --extract 'name'")

if __name__=='__main__': main()
