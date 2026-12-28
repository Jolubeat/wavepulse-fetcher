"""Le a altura das ondas (swh) dos ficheiros GRIB2 abertos do ECMWF, so nos pontos pedidos, com numpy e mais nada.

Porque nao uma biblioteca: a do ECMWF (eccodes) nao vem pronta para o Python do Windows e o portatil tem pouco espaco.
Formato: grelha regular (modelo 3.0), mapa de bits do mar (seccao 6) e dados comprimidos em CCSDS 121.0-B (modelo 5.42).
Cada bloco de amostras diz quanto ocupa, por isso salta-se de bloco em bloco e so se reconstroem os troços precisos.
Uma mensagem com outro formato da erro: nunca se adivinha.
"""
from __future__ import annotations

import struct

import numpy as np


def _s16(x: int) -> int:
    """Inteiro com sinal do GRIB (bit de sinal + valor)."""
    return -(x & 0x7FFF) if x & 0x8000 else x


def _s32(x: int) -> int:
    return -(x & 0x7FFFFFFF) if x & 0x80000000 else x


def _u32s(b: bytes, *pos: int) -> list[int]:
    return [struct.unpack(">I", b[p:p + 4])[0] for p in pos]


def seccoes(g: bytes) -> dict[int, bytes]:
    if g[:4] != b"GRIB" or g[7] != 2 or g[-4:] != b"7777":
        raise ValueError("nao e uma mensagem GRIB2 completa")
    p, out = 16, {}
    while g[p:p + 4] != b"7777":
        n, s = struct.unpack(">IB", g[p:p + 5])
        if n < 5 or p + n > len(g):
            raise ValueError("seccao GRIB2 cortada")
        out[s] = g[p:p + n]
        p += n
    return out


class Grelha:
    def __init__(self, s3: bytes, s6: bytes):
        if struct.unpack(">H", s3[12:14])[0] != 0:
            raise ValueError("grelha que nao e regular em latitude e longitude")
        self.ni, self.nj = _u32s(s3, 30, 34)
        self.la1, self.lo1 = (_s32(x) / 1e6 for x in _u32s(s3, 46, 50))
        self.di, self.dj = (x / 1e6 for x in _u32s(s3, 63, 67))
        if s3[71] & 0b11100000:
            raise ValueError("ordem de varrimento inesperada")
        if s6[5] != 0:
            raise ValueError("mensagem sem mapa de bits")
        self.mar = np.unpackbits(np.frombuffer(s6, np.uint8, offset=6))[:self.ni * self.nj].astype(bool)
        self.ordem = np.cumsum(self.mar) - 1      # posicao de cada celula de mar nos dados comprimidos

    def celula(self, lat: float, lon: float, raio: int = 2) -> tuple[int, float] | None:
        """(indice da celula de mar mais perto, distancia em km), procurando ate `raio` celulas para cada lado."""
        j0, i0 = round((self.la1 - lat) / self.dj), round(((lon - self.lo1) % 360) / self.di)
        melhor = None
        for j in range(j0 - raio, j0 + raio + 1):
            for i in range(i0 - raio, i0 + raio + 1):
                if not 0 <= j < self.nj:
                    continue
                k = j * self.ni + i % self.ni
                if not self.mar[k]:
                    continue
                dy = (self.la1 - j * self.dj - lat) * 111.2
                dx = ((self.lo1 + i * self.di - lon + 180) % 360 - 180) * 111.2 * np.cos(np.radians(lat))
                d = float(np.hypot(dx, dy))
                if melhor is None or d < melhor[1]:
                    melhor = (k, d)
        return melhor


def _amostras(dados: bytes, total: int, bits: int, bloco: int, rsi: int, quais: np.ndarray, conferir: bool) -> dict[int, int]:
    """Valores inteiros das amostras `quais` (ordenadas). Salta os blocos que nao interessam."""
    b = np.unpackbits(np.frombuffer(dados, np.uint8))
    uns = np.flatnonzero(b)
    antes = np.concatenate([[0], np.cumsum(b, dtype=np.int32)])     # quantos 1 ha antes de cada bit
    id_bits = 3 if bits <= 8 else 4 if bits <= 16 else 5
    cru, xmax = (1 << id_bits) - 1, (1 << bits) - 1
    pesos_id = (1 << np.arange(id_bits)[::-1]).tolist()

    def inteiro(p: int, n: int) -> int:
        return int("".join("1" if x else "0" for x in b[p:p + n]), 2) if n else 0

    def tabela(p: int, linhas: int, n: int) -> np.ndarray:
        return b[p:p + linhas * n].reshape(linhas, n) @ (1 << np.arange(n)[::-1]) if n else np.zeros(linhas, np.int64)

    n_blocos, por_rsi = -(-total // bloco), bloco * rsi
    precisos = {}
    for q in quais.tolist():
        precisos.setdefault(q // por_rsi, []).append(q)
    ultimo_rsi = max(precisos) if precisos else -1
    out: dict[int, int] = {}
    p, bl = 0, 0
    lb = b.tolist() if len(b) < 60_000 else None
    while bl < n_blocos:
        r = bl // rsi
        if r > ultimo_rsi and not conferir:
            break
        quer = r in precisos
        fim_rsi, deltas, ref = min(bl + rsi, n_blocos), [], 0
        primeiro = True
        while bl < fim_rsi:
            ident = 0
            for x, w in zip((lb or b)[p:p + id_bits], pesos_id):
                if x:
                    ident += w
            p += id_bits
            if ident == cru:                                  # bloco sem compressao
                v = tabela(p, bloco, bits) if quer or primeiro else None
                p += bloco * bits
                if primeiro:
                    ref = int(v[0])
                    v = v[1:]
                if quer:
                    deltas.append(v)
                bl += 1
            elif ident == 0:                                  # pouca variacao
                sel = b[p]
                p += 1
                if primeiro:
                    ref = inteiro(p, bits)
                    p += bits
                if sel == 0:                                  # blocos so com zeros
                    f = int(uns[antes[p]])
                    n = f - p + 1
                    p = f + 1
                    na_rsi = bl % rsi
                    if n == 5:
                        n = min(fim_rsi - bl, 64 - na_rsi % 64)
                    elif n > 5:
                        n -= 1
                    if quer:
                        deltas.append(np.zeros(n * bloco - (1 if primeiro else 0), np.int64))
                    bl += n
                else:                                         # segunda extensao: pares de amostras num so codigo
                    a = antes[p]
                    f = uns[a:a + bloco // 2]
                    m = np.diff(f, prepend=p - 1) - 1
                    p = int(f[-1]) + 1
                    if quer:
                        s = ((np.sqrt(8.0 * m + 1) - 1) / 2).astype(np.int64)
                        d1 = m - s * (s + 1) // 2
                        v = np.stack([s - d1, d1], 1).ravel()
                        deltas.append(v[1:] if primeiro else v)
                    bl += 1
            else:                                             # codigo unario + k bits
                k = ident - 1
                if primeiro:
                    ref = inteiro(p, bits)
                    p += bits
                n = bloco - (1 if primeiro else 0)
                a = antes[p]
                fim = int(uns[a + n - 1]) + 1
                if quer:
                    alto = np.diff(uns[a:a + n], prepend=p - 1) - 1
                    deltas.append((alto << k) + tabela(fim, n, k))
                p = fim + n * k
                bl += 1
            primeiro = False
        if quer:                                              # desfaz as diferencas ate a ultima amostra precisa
            alvo = precisos[r]
            base, x, ate = r * por_rsi, ref, alvo[-1] - r * por_rsi
            serie = [x]
            for d in np.concatenate(deltas)[:ate].tolist():
                teto = xmax - x if x > xmax >> 1 else x
                if (d + 1) >> 1 <= teto:
                    x += -((d + 1) >> 1) if d & 1 else d >> 1
                else:
                    x = xmax - d if x > xmax >> 1 else d
                serie.append(x)
            for q in alvo:
                out[q] = serie[q - base]
    if conferir and not 0 <= len(b) - p < 8:
        raise ValueError(f"sobraram {len(b) - p} bits: descompressao errada")
    return out


def valores(g: bytes, celulas: list[int], grelha: Grelha | None = None, conferir: bool = False) -> np.ndarray:
    """Altura (m) nas celulas pedidas (indices de Grelha.celula). NaN onde o modelo nao tem mar."""
    s = seccoes(g)
    gr = grelha if grelha is not None and grelha.bruto == s[6] else Grelha(s[3], s[6])
    s5, s7 = s[5], s[7]
    total, modelo = struct.unpack(">IH", s5[5:11])
    if modelo != 42:
        raise ValueError(f"compressao 5.{modelo} desconhecida")
    R = struct.unpack(">f", s5[11:15])[0]
    E, D = (_s16(x) for x in struct.unpack(">HH", s5[15:19]))
    bits, marcas, bloco, rsi = s5[19], s5[21], s5[22], struct.unpack(">H", s5[23:25])[0]
    if marcas & 0b1100 != 0b1100 or marcas & 0b110001:
        raise ValueError(f"opcoes CCSDS inesperadas ({marcas})")
    out = np.full(len(celulas), np.nan)
    if total != int(gr.mar.sum()):
        raise ValueError("o mapa de bits nao bate com os dados")
    if bits == 0:
        out[[i for i, c in enumerate(celulas) if gr.mar[c]]] = R / 10 ** D
        return out
    pos = {i: int(gr.ordem[c]) for i, c in enumerate(celulas) if gr.mar[c]}
    v = _amostras(s7[5:], total, bits, bloco, rsi, np.unique(list(pos.values())).astype(np.int64), conferir)
    for i, q in pos.items():
        out[i] = (R + v[q] * 2.0 ** E) / 10.0 ** D
    return out


def ler_grelha(g: bytes) -> Grelha:
    s = seccoes(g)
    gr = Grelha(s[3], s[6])
    gr.bruto = s[6]
    return gr
