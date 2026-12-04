// ═══════════════════════════════════════════════════════════════════════
// TFAEL-OMNI — Geolokasi Foto
// Unggah foto → koordinat dari metadata (tanpa AI) → opsional dipertajam
// dengan AI → kandidat tampil di peta beserta radius ketidakpastiannya.
//
// Fitur ini menentukan lokasi TEMPAT, bukan mengenali orang. Server yang
// memutuskan apakah fitur aktif, siapa yang berizin, dan sisa kuotanya;
// komponen ini hanya menampilkan keputusan itu.
// ═══════════════════════════════════════════════════════════════════════

import { useCallback, useEffect, useRef, useState } from 'react';
import { cn } from '@/lib/utils';
import { ApiError } from '@/api/client';
import {
  photoGeoInfo, photoGeoRefine, photoGeoSendToMap, photoGeoStart, photoGeoStatus, photoGeoVerdict,
} from '@/api/endpoints';
import type { PhotoGeoCandidate, PhotoGeoInfo, PhotoGeoJob, PhotoGeoVerdict } from '@/types/api';
import { useToast } from '@/hooks/useToast';
import { Button } from '@/components/ui/Button/Button';
import { EmptyState } from '@/components/ui/EmptyState/EmptyState';
import { TextArea } from '@/components/ui/Input/Input';
import { Panel } from '@/components/ui/Panel/Panel';
import { candidateColor, PhotoGeoMap } from './PhotoGeoMap';

const POLL_MS = 2500;
const ACCEPT = 'image/jpeg,image/png,image/webp';
const MIN_REASON = 5;

const TINGKAT_LABEL: Record<PhotoGeoCandidate['tingkat'], string> = {
  jalan: 'tingkat jalan', kota: 'tingkat kota', wilayah: 'tingkat wilayah', negara: 'tingkat negara',
};

function fmtRadius(m: number): string {
  if (m < 1000) return `±${Math.round(m)} m`;
  return `±${(m / 1000).toLocaleString('id-ID', { maximumFractionDigits: m < 10000 ? 1 : 0 })} km`;
}

function streetViewUrl(c: PhotoGeoCandidate): string {
  return `https://www.google.com/maps/@?api=1&map_action=pano&viewpoint=${c.lat},${c.lon}`;
}

function errorText(e: unknown, fallback: string): string {
  return e instanceof ApiError && e.message ? e.message : fallback;
}

function fileToBase64(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result).split(',', 2)[1] ?? '');
    reader.onerror = () => reject(reader.error);
    reader.readAsDataURL(file);
  });
}

/** Satu baris narasi yang muncul seperti diketik. Langsung utuh bila pengguna meminta gerak dikurangi. */
function TypedLine({ text }: { text: string }) {
  const [shown, setShown] = useState(() =>
    window.matchMedia('(prefers-reduced-motion: reduce)').matches ? text.length : 0);
  useEffect(() => {
    if (shown >= text.length) return;
    const id = setTimeout(() => setShown(n => Math.min(text.length, n + 2)), 18);
    return () => clearTimeout(id);
  }, [shown, text.length]);
  return <span>{text.slice(0, shown)}</span>;
}

interface PhotoGeoProps {
  /** false selagi tab lain yang tampil. Komponen tetap terpasang supaya pencarian yang berjalan tidak hilang. */
  active: boolean;
}

export function PhotoGeo({ active }: PhotoGeoProps) {
  const [info, setInfo] = useState<PhotoGeoInfo | null>(null);
  const [infoError, setInfoError] = useState('');
  const [file, setFile] = useState<File | null>(null);
  const [preview, setPreview] = useState('');
  const [reason, setReason] = useState('');
  const [noPeople, setNoPeople] = useState(false);
  const [job, setJob] = useState<PhotoGeoJob | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [selected, setSelected] = useState(0);
  const inputRef = useRef<HTMLInputElement | null>(null);
  const { toast } = useToast();

  useEffect(() => {
    let alive = true;
    photoGeoInfo()
      .then(res => { if (alive) setInfo(res); })
      .catch(e => { if (alive) setInfoError(errorText(e, 'Status fitur tidak bisa dimuat.')); });
    return () => { alive = false; };
  }, []);

  // Pratinjau memakai URL blob lokal; foto baru dikirim ke server saat tombol ditekan.
  useEffect(() => {
    if (!file) { setPreview(''); return; }
    const url = URL.createObjectURL(file);
    setPreview(url);
    return () => URL.revokeObjectURL(url);
  }, [file]);

  // Selagi AI berjalan, tanyakan status tiap beberapa detik.
  const jobId = job?.job_id;
  const running = job?.status === 'running';
  useEffect(() => {
    if (!jobId || !running) return;
    let alive = true;
    const id = setInterval(async () => {
      try {
        const res = await photoGeoStatus(jobId);
        if (!alive) return;
        setJob(res);
        if (res.status === 'done') setSelected(Math.max(0, res.candidates.findIndex(c => c.sumber === 'ai')));
      } catch (e) {
        if (!alive) return;
        setError(errorText(e, 'Status pencarian tidak bisa dimuat.'));
        setJob(j => (j ? { ...j, status: 'error' } : j));
      }
    }, POLL_MS);
    return () => { alive = false; clearInterval(id); };
  }, [jobId, running]);

  const pickFile = useCallback((f: File | undefined) => {
    if (!f) return;
    setError('');
    if (!ACCEPT.split(',').includes(f.type)) {
      setError('Format foto tidak didukung. Pakai JPEG, PNG, atau WebP.');
      return;
    }
    if (info?.max_bytes && f.size > info.max_bytes) {
      setError(`Foto lebih dari ${Math.round(info.max_bytes / 1048576)} MB. Perkecil dulu.`);
      return;
    }
    setFile(f);
    setJob(null);
    setSelected(0);
  }, [info]);

  const reset = useCallback(() => {
    setFile(null);
    setJob(null);
    setError('');
    setSelected(0);
    setNoPeople(false);
    if (inputRef.current) inputRef.current.value = '';
  }, []);

  const handleStart = useCallback(async () => {
    if (!file) return;
    setBusy(true);
    setError('');
    try {
      const res = await photoGeoStart(await fileToBase64(file), reason.trim(), noPeople);
      setJob(res);
      setSelected(0);
    } catch (e) {
      setError(errorText(e, 'Foto tidak bisa diproses.'));
    } finally {
      setBusy(false);
    }
  }, [file, reason, noPeople]);

  const handleRefine = useCallback(async () => {
    if (!job) return;
    setBusy(true);
    setError('');
    try {
      const res = await photoGeoRefine(job.job_id);
      setInfo(i => (i ? { ...i, quota: res.quota } : i));
      setJob({ ...job, status: 'running', narration: [], error: '', unknown: false, reasons: [], rejected: '' });
    } catch (e) {
      setError(errorText(e, 'AI tidak bisa dijalankan.'));
    } finally {
      setBusy(false);
    }
  }, [job]);

  const handleVerdict = useCallback(async (index: number, verdict: PhotoGeoVerdict) => {
    if (!job) return;
    try {
      setJob(await photoGeoVerdict(job.job_id, index, verdict));
      toast(verdict === 'terverifikasi' ? 'Kandidat ditandai terverifikasi' : 'Kandidat ditandai salah', 'ok');
    } catch (e) {
      toast(errorText(e, 'Tanda tidak bisa disimpan.'), 'error');
    }
  }, [job, toast]);

  const handleSendToMap = useCallback(async (index: number) => {
    if (!job) return;
    try {
      setJob(await photoGeoSendToMap(job.job_id, index));
      toast('Kandidat dikirim ke peta C4ISR', 'ok');
    } catch (e) {
      toast(errorText(e, 'Kandidat tidak bisa dikirim ke peta.'), 'error');
    }
  }, [job, toast]);

  // ── Fitur tidak tersedia ────────────────────────────────────────────
  if (!info) {
    return <EmptyState title={infoError || 'Memuat status fitur…'} />;
  }
  if (!info.enabled) {
    return (
      <EmptyState
        icon="📍"
        title="Geolokasi Foto tidak tersedia"
        description={info.reason || 'Fitur ini tidak aktif di server ini.'}
      />
    );
  }

  const quota = info.quota;
  const quotaLeft = quota?.left ?? 0;
  const autoBlur = !!info.people_blur;
  const canStart = !!file && !job && !busy && reason.trim().length >= MIN_REASON && (noPeople || autoBlur);
  const canRefine = !!job && (job.status === 'ready' || job.status === 'error') && job.has_image
    && !busy && !!info.ai_ready && quotaLeft > 0;
  const candidates = job?.candidates ?? [];
  const aiNote = !info.ai_ready
    ? info.ai_reason || 'AI belum disiapkan di server.'
    : quotaLeft <= 0
      ? `Kuota AI Anda habis (${quota?.limit ?? 0} per ${quota?.window_hours ?? 24} jam).`
      : `Sisa kuota AI: ${quotaLeft} dari ${quota?.limit ?? 0} per ${quota?.window_hours ?? 24} jam.`;

  return (
    <div className="grid grid-cols-[minmax(300px,400px)_1fr] items-start gap-3 p-3.5 max-[768px]:grid-cols-1">
      {/* ── Kiri: foto, alasan, tombol, lalu narasi AI ───────────────── */}
      <div className="flex min-w-0 flex-col gap-3">
        <Panel title="Foto dan alasan" icon="📍">
          <input
            ref={inputRef}
            type="file"
            accept={ACCEPT}
            className="hidden"
            onChange={e => pickFile(e.target.files?.[0])}
          />
          {preview ? (
            <img src={preview} alt="Pratinjau foto yang dipilih" className="mb-2.5 max-h-[240px] w-full rounded-md border border-border-dim object-contain bg-background-deep" />
          ) : (
            <button
              type="button"
              className="mb-2.5 w-full rounded-lg border-2 border-dashed border-border-dim px-4 py-8 text-center font-mono text-xs text-foreground-muted transition-colors hover:border-accent-steel hover:text-accent-steel"
              onClick={() => inputRef.current?.click()}
              onDragOver={e => e.preventDefault()}
              onDrop={e => { e.preventDefault(); pickFile(e.dataTransfer.files[0]); }}
            >
              <div>Klik atau seret foto ke sini</div>
              <div className="mt-1 text-[10px] opacity-60">JPEG, PNG, atau WebP. Foto tidak disimpan di server.</div>
            </button>
          )}

          <TextArea
            label="Alasan pencarian (wajib, tercatat di jejak audit)"
            placeholder="Misalnya: memverifikasi lokasi foto laporan banjir"
            value={reason}
            maxLength={200}
            disabled={!!job}
            onChange={e => setReason(e.target.value)}
          />

          {autoBlur ? (
            <p className="mt-2.5 text-[11px] leading-snug text-foreground-muted">
              Orang di foto disamarkan otomatis sebelum foto dikirim ke model, dan foto yang subjek utamanya orang ditolak.
              Fitur ini hanya untuk menentukan lokasi tempat.
              {job && job.people_blurred !== null && (
                <span className="text-foreground">
                  {job.people_blurred > 0
                    ? ` Pada foto ini ${job.people_blurred} orang disamarkan.`
                    : ' Tidak ada orang yang terdeteksi pada foto ini.'}
                </span>
              )}
            </p>
          ) : (
            <>
              <label className="mt-2.5 flex cursor-pointer items-start gap-2 text-xs leading-snug text-foreground">
                <input
                  type="checkbox"
                  className="mt-0.5 accent-primary"
                  checked={noPeople}
                  disabled={!!job}
                  onChange={e => setNoPeople(e.target.checked)}
                />
                <span>Subjek utama foto ini bukan orang.</span>
              </label>
              <p className="mt-1.5 text-[11px] leading-snug text-foreground-muted">
                Penyamaran orang tidak aktif di server ini. Jangan mengunggah foto potret atau foto yang menonjolkan orang.
                Fitur ini hanya untuk menentukan lokasi tempat.
              </p>
            </>
          )}

          {error && (
            <div role="alert" className="mt-2.5 rounded border border-destructive bg-[rgba(217,87,61,0.1)] px-2.5 py-1.5 text-xs text-destructive">
              {error}
            </div>
          )}

          <div className="mt-3 flex flex-wrap gap-2">
            {!job && (
              <Button variant="primary" disabled={!canStart} onClick={handleStart}>
                {busy ? 'Membaca…' : 'Baca lokasi'}
              </Button>
            )}
            {job && job.status !== 'done' && (
              <Button variant="amber" disabled={!canRefine} onClick={handleRefine}>
                {job.status === 'running' ? 'AI sedang bekerja…' : job.status === 'error' ? 'Coba lagi dengan AI' : 'Pertajam dengan AI'}
              </Button>
            )}
            {(file || job) && (
              <Button variant="ghost" disabled={busy || job?.status === 'running'} onClick={reset}>Foto lain</Button>
            )}
          </div>
          {job && job.status !== 'done' && (
            <p className="mt-2 text-[11px] leading-snug text-foreground-muted">
              {aiNote} Foto dikirim ke penyedia model tanpa metadata.
            </p>
          )}
        </Panel>

          {job && (job.status === 'running' || job.narration.length > 0) && (
            <Panel title="Narasi AI" icon="📝">
              <ol className="flex flex-col gap-1.5 text-xs leading-snug text-foreground" aria-live="polite">
                {job.narration.map((line, i) => (
                  // baris narasi hanya bertambah di akhir, jadi indeks aman dipakai sebagai key
                  <li key={i} className="flex gap-2">
                    <span className="shrink-0 font-mono text-foreground-muted">{i + 1}.</span>
                    <TypedLine text={line} />
                  </li>
                ))}
                {job.status === 'running' && (
                  <li className="font-mono text-foreground-muted">
                    {job.narration.length === 0 ? 'Mengirim foto ke model…' : 'Memeriksa…'}
                  </li>
                )}
              </ol>
            </Panel>
          )}
      </div>

      {/* ── Kanan: peta dan kandidat ─────────────────────────────────── */}
      <div className="flex min-w-0 flex-col gap-3">
        <Panel title="Peta kandidat" icon="🗺️" noPad>
          <PhotoGeoMap candidates={candidates} selected={selected} onSelect={setSelected} active={active} />
        </Panel>

        {job && (
          <Panel title={`Kandidat lokasi (${candidates.length})`} icon="🎯">
            {candidates.length === 0 && job.status === 'ready' && (
              <p className="text-xs text-foreground-muted">
                Foto ini tidak membawa koordinat di metadatanya. Lanjutkan dengan AI untuk menebak dari isi gambar.
              </p>
            )}
            {job.rejected === 'subjek_orang' && (
              <p className="mb-2 text-xs text-secondary">Model menolak foto ini karena subjek utamanya orang.</p>
            )}
            {job.unknown && (
              <div className="mb-2 text-xs text-foreground-muted">
                <p>AI tidak bisa menentukan lokasinya.</p>
                {job.reasons.length > 0 && (
                  <ul className="mt-1 list-disc pl-4">{job.reasons.map(r => <li key={r}>{r}</li>)}</ul>
                )}
              </div>
            )}
            {job.status === 'error' && job.error && (
              <p className="mb-2 text-xs text-destructive">{job.error}</p>
            )}

            <div className="flex flex-col gap-2">
              {candidates.map((c, i) => (
                <div
                  key={`${c.sumber}-${c.lat}-${c.lon}`}
                  className={cn(
                    'rounded-md border bg-background-card px-3 py-2.5 transition-colors',
                    i === selected ? 'border-border-accent' : 'border-border-dim',
                  )}
                >
                  <button type="button" className="flex w-full items-start gap-2 text-left" onClick={() => setSelected(i)}>
                    <span className="mt-1 h-2.5 w-2.5 shrink-0 rounded-full" style={{ background: candidateColor(c) }} />
                    <span className="min-w-0 flex-1">
                      <span className="block text-[13px] font-semibold text-foreground">{c.tempat || 'Tanpa nama tempat'}</span>
                      {c.wilayah && <span className="block text-xs text-foreground-muted">{c.wilayah}</span>}
                    </span>
                    <span className="shrink-0 rounded border border-border-dim px-1.5 py-0.5 font-mono text-[10px] uppercase text-foreground-muted">
                      {c.sumber === 'metadata' ? 'dari metadata' : 'dari AI'}
                    </span>
                  </button>

                  <div className="mt-1.5 font-mono text-[11px] text-foreground-muted">
                    {c.lat.toFixed(6)}, {c.lon.toFixed(6)} · radius {fmtRadius(c.radius_m)} · {TINGKAT_LABEL[c.tingkat]} · yakin {c.yakin}
                  </div>
                  {c.bukti.length > 0 && (
                    <ul className="mt-1.5 list-disc pl-4 text-xs leading-snug text-foreground">
                      {c.bukti.map(b => <li key={b}>{b}</li>)}
                    </ul>
                  )}

                  <div className="mt-2 flex flex-wrap items-center gap-1.5">
                    <a
                      href={streetViewUrl(c)}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="inline-flex items-center rounded-md border border-border-dim bg-background-card px-2 py-[3px] text-2xs font-semibold text-foreground no-underline hover:border-border-accent hover:bg-background-hover"
                    >
                      Buka street view ↗
                    </a>
                    <Button
                      size="sm"
                      variant={c.verdict === 'terverifikasi' ? 'primary' : 'default'}
                      disabled={job.status === 'running' || !!c.on_map}
                      aria-pressed={c.verdict === 'terverifikasi'}
                      onClick={() => handleVerdict(i, 'terverifikasi')}
                    >
                      Terverifikasi
                    </Button>
                    <Button
                      size="sm"
                      variant={c.verdict === 'salah' ? 'danger' : 'default'}
                      disabled={job.status === 'running' || !!c.on_map}
                      aria-pressed={c.verdict === 'salah'}
                      onClick={() => handleVerdict(i, 'salah')}
                    >
                      Salah
                    </Button>
                    {c.on_map ? (
                      <span className="font-mono text-[10px] uppercase text-accent-olive">Sudah di peta C4ISR</span>
                    ) : c.verdict === 'terverifikasi' && (
                      <Button size="sm" disabled={job.status === 'running'} onClick={() => handleSendToMap(i)}>
                        Kirim ke peta C4ISR
                      </Button>
                    )}
                  </div>
                </div>
              ))}
            </div>
          </Panel>
        )}

      </div>
    </div>
  );
}
