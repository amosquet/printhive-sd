export const FILAMENT_DIAMETER_MM = 1.75;
export const FILAMENT_CROSS_SECTION_MM2 = Math.PI * (FILAMENT_DIAMETER_MM / 2) ** 2;

export const MATERIAL_DENSITIES_G_CM3: Record<string, number> = {
  PLA: 1.24,
  PETG: 1.27,
  ABS: 1.04,
  ASA: 1.07,
  TPU: 1.21,
};

export function materialDensityGCm3(material: string): number {
  const key = material.trim().toUpperCase();
  return MATERIAL_DENSITIES_G_CM3[key] ?? 1.24;
}

/**
 * Compute closed triangle mesh volume in mm³ using signed tetrahedron volumes.
 * `positions` is a flat array of triangle vertices [x0, y0, z0, x1, y1, z1, x2, y2, z2, ...].
 */
export function computeMeshVolumeMm3(positions: Float32Array | ArrayLike<number>): number {
  const len = positions.length - (positions.length % 9);
  if (len < 9) return 0;

  let signedSum = 0;
  for (let i = 0; i < len; i += 9) {
    const x0 = positions[i]!;
    const y0 = positions[i + 1]!;
    const z0 = positions[i + 2]!;
    const x1 = positions[i + 3]!;
    const y1 = positions[i + 4]!;
    const z1 = positions[i + 5]!;
    const x2 = positions[i + 6]!;
    const y2 = positions[i + 7]!;
    const z2 = positions[i + 8]!;

    const cx = y1 * z2 - z1 * y2;
    const cy = z1 * x2 - x1 * z2;
    const cz = x1 * y2 - y1 * x2;
    signedSum += x0 * cx + y0 * cy + z0 * cz;
  }

  return Math.abs(signedSum) / 6;
}

export interface FilamentEstimateInput {
  positions?: Float32Array | null;
  sliceFilamentMm?: number | null;
  material: string;
  infill: number;
  walls: number;
  layerHeight: number;
  supports?: string;
  supportSeconds?: number;
  estimatedSeconds?: number;
  copies: number;
}

export interface FilamentEstimateResult {
  grams: number;
  meters: number;
  source: 'sliced' | 'estimated';
  supportGrams: number;
}

function round1(value: number): number {
  return Math.round(value * 10) / 10;
}

function round2(value: number): number {
  return Math.round(value * 100) / 100;
}

export function estimateFilament(opts: FilamentEstimateInput): FilamentEstimateResult {
  const copies = Math.max(1, Math.round(opts.copies || 1));
  const density = materialDensityGCm3(opts.material);

  if (
    typeof opts.sliceFilamentMm === 'number' &&
    Number.isFinite(opts.sliceFilamentMm) &&
    opts.sliceFilamentMm > 0
  ) {
    const totalMm = opts.sliceFilamentMm * copies;
    const volumeCm3 = (totalMm * FILAMENT_CROSS_SECTION_MM2) / 1000;
    const grams = volumeCm3 * density;
    return {
      grams: round1(grams),
      meters: round2(totalMm / 1000),
      source: 'sliced',
      supportGrams: 0,
    };
  }

  const meshVolumeMm3 = opts.positions ? computeMeshVolumeMm3(opts.positions) : 0;
  if (meshVolumeMm3 <= 0) {
    return { grams: 0, meters: 0, source: 'estimated', supportGrams: 0 };
  }

  const walls = Math.max(1, opts.walls || 2);
  const infillPct = Math.max(0, Math.min(100, opts.infill ?? 15));
  const layerFactor = opts.layerHeight > 0 && opts.layerHeight < 0.16 ? 1.04 : 1.0;
  const shellFraction = Math.min(1, 0.12 * walls + 0.08);
  const fillRatio = Math.min(1, shellFraction + (1 - shellFraction) * (infillPct / 100));

  const partPlasticMm3 = meshVolumeMm3 * fillRatio * layerFactor;

  let supportRatio = 0;
  if (
    typeof opts.supportSeconds === 'number' &&
    typeof opts.estimatedSeconds === 'number' &&
    opts.supportSeconds > 0 &&
    opts.estimatedSeconds > 0
  ) {
    supportRatio = Math.min(0.65, (opts.supportSeconds / opts.estimatedSeconds) * 0.85);
  } else if (opts.supports && opts.supports !== 'none') {
    supportRatio = opts.supports === 'tree' ? 0.08 : 0.12;
  }

  const supportMm3 = partPlasticMm3 * supportRatio;
  const totalMm3 = (partPlasticMm3 + supportMm3) * copies;

  const totalGrams = (totalMm3 / 1000) * density;
  const supportGrams = ((supportMm3 * copies) / 1000) * density;
  const totalFilamentMm = totalMm3 / FILAMENT_CROSS_SECTION_MM2;

  return {
    grams: round1(totalGrams),
    meters: round2(totalFilamentMm / 1000),
    source: 'estimated',
    supportGrams: round1(supportGrams),
  };
}
