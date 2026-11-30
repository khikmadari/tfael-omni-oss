// ═══════════════════════════════════════════════════════════════════════
// TFAEL-OMNI — Geolokasi Foto · peta kandidat
// Tiap kandidat tampil sebagai titik dengan lingkaran radius ketidakpastian.
// ═══════════════════════════════════════════════════════════════════════

import { useEffect, useRef } from 'react';
import L from 'leaflet';
import 'leaflet/dist/leaflet.css';
import type { PhotoGeoCandidate } from '@/types/api';

interface PhotoGeoMapProps {
  candidates: PhotoGeoCandidate[];
  selected: number;
  onSelect: (index: number) => void;
  /** false selagi tab disembunyikan; peta menghitung ulang ukurannya saat tab tampil lagi. */
  active: boolean;
}

/** Warna tanda mengikuti status kandidat, bukan urutannya. */
export function candidateColor(c: PhotoGeoCandidate): string {
  if (c.verdict === 'terverifikasi') return '#93ad57';
  if (c.verdict === 'salah') return '#8a8070';
  return c.sumber === 'metadata' ? '#6f93a0' : '#f2a93b';
}

export function PhotoGeoMap({ candidates, selected, onSelect, active }: PhotoGeoMapProps) {
  const containerRef = useRef<HTMLDivElement>(null);
  const mapRef = useRef<L.Map | null>(null);
  const layerRef = useRef<L.LayerGroup | null>(null);
  const onSelectRef = useRef(onSelect);
  useEffect(() => { onSelectRef.current = onSelect; }, [onSelect]);

  useEffect(() => {
    if (mapRef.current || !containerRef.current) return;
    const map = L.map(containerRef.current, { center: [-2.5, 118], zoom: 4, zoomControl: true });
    if (map.attributionControl) map.attributionControl.setPrefix(false);
    L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
      maxZoom: 19,
      subdomains: 'abc',
      attribution: '&copy; OpenStreetMap Contributors',
      crossOrigin: true,
    }).addTo(map);
    layerRef.current = L.layerGroup().addTo(map);
    mapRef.current = map;
    return () => {
      map.remove();
      mapRef.current = null;
      layerRef.current = null;
    };
  }, []);

  // Gambar ulang tanda tiap kali daftar kandidat atau pilihan berubah.
  useEffect(() => {
    const layer = layerRef.current;
    if (!layer) return;
    layer.clearLayers();
    candidates.forEach((c, i) => {
      const color = candidateColor(c);
      const chosen = i === selected;
      L.circle([c.lat, c.lon], {
        radius: c.radius_m, color, weight: chosen ? 2 : 1, opacity: chosen ? 0.9 : 0.5,
        fillColor: color, fillOpacity: chosen ? 0.16 : 0.06, interactive: false,
      }).addTo(layer);
      L.circleMarker([c.lat, c.lon], {
        radius: chosen ? 8 : 6, color: '#0c0a06', weight: 2, fillColor: color, fillOpacity: 1,
      }).on('click', () => onSelectRef.current(i)).addTo(layer);
    });
  }, [candidates, selected]);

  // Bawa peta ke kandidat terpilih; radiusnya ikut terlihat utuh.
  const target = candidates[selected];
  const lat = target?.lat;
  const lon = target?.lon;
  const radius = target?.radius_m;
  useEffect(() => {
    const map = mapRef.current;
    if (!map || !active) return;
    map.invalidateSize();
    if (lat === undefined || lon === undefined || radius === undefined) return;
    map.fitBounds(L.latLng(lat, lon).toBounds(Math.max(radius, 150) * 2.4), { maxZoom: 17, animate: false });
  }, [lat, lon, radius, active]);

  return <div ref={containerRef} className="h-[380px] w-full max-[768px]:h-[280px]" aria-label="Peta kandidat lokasi" />;
}
