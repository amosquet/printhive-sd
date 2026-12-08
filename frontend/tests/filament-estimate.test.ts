import { describe, expect, test } from 'bun:test';
import {
  FILAMENT_CROSS_SECTION_MM2,
  computeMeshVolumeMm3,
  estimateFilament,
} from '../src/scripts/filament-estimate';

/** Build a 10x10x10 mm cube mesh (12 triangles, 36 vertices, 108 floats). */
function makeCubePositions(size = 10): Float32Array {
  const s = size;
  const v = [
    [0, 0, 0],
    [s, 0, 0],
    [s, s, 0],
    [0, s, 0],
    [0, 0, s],
    [s, 0, s],
    [s, s, s],
    [0, s, s],
  ];
  const tris = [
    // bottom (z = 0)
    [0, 2, 1],
    [0, 3, 2],
    // top (z = s)
    [4, 5, 6],
    [4, 6, 7],
    // front (y = 0)
    [0, 1, 5],
    [0, 5, 4],
    // back (y = s)
    [2, 3, 7],
    [2, 7, 6],
    // left (x = 0)
    [0, 4, 7],
    [0, 7, 3],
    // right (x = s)
    [1, 2, 6],
    [1, 6, 5],
  ];
  const out = new Float32Array(tris.length * 9);
  let idx = 0;
  for (const [a, b, c] of tris) {
    out.set(v[a]!, idx);
    out.set(v[b]!, idx + 3);
    out.set(v[c]!, idx + 6);
    idx += 9;
  }
  return out;
}

describe('filament-estimate', () => {
  test('computeMeshVolumeMm3 computes exact volume of a 10mm cube', () => {
    const cube = makeCubePositions(10);
    expect(computeMeshVolumeMm3(cube)).toBeCloseTo(1000, 3);
    expect(computeMeshVolumeMm3(new Float32Array())).toBe(0);
  });

  test('uses exact sliced filament length when sliceFilamentMm is provided', () => {
    const res = estimateFilament({
      sliceFilamentMm: 4000,
      material: 'PLA',
      infill: 15,
      walls: 2,
      layerHeight: 0.2,
      copies: 2,
    });
    const expectedGrams = ((8000 * FILAMENT_CROSS_SECTION_MM2) / 1000) * 1.24;
    expect(res.source).toBe('sliced');
    expect(res.meters).toBe(8);
    expect(res.grams).toBeCloseTo(expectedGrams, 1);
  });

  test('reflects material density differences and copies scaling', () => {
    const cube = makeCubePositions(20); // 8000 mm3
    const pla = estimateFilament({
      positions: cube,
      material: 'PLA',
      infill: 20,
      walls: 2,
      layerHeight: 0.2,
      supports: 'none',
      copies: 1,
    });
    const petg = estimateFilament({
      positions: cube,
      material: 'PETG',
      infill: 20,
      walls: 2,
      layerHeight: 0.2,
      supports: 'none',
      copies: 1,
    });
    const plaTwo = estimateFilament({
      positions: cube,
      material: 'PLA',
      infill: 20,
      walls: 2,
      layerHeight: 0.2,
      supports: 'none',
      copies: 2,
    });

    expect(pla.source).toBe('estimated');
    expect(petg.grams).toBeGreaterThan(pla.grams);
    expect(plaTwo.meters).toBeCloseTo(pla.meters * 2, 1);
    expect(plaTwo.grams).toBeCloseTo(pla.grams * 2, 1);
  });

  test('adds support overhead when supportSeconds or support mode is active', () => {
    const cube = makeCubePositions(20);
    const noSupport = estimateFilament({
      positions: cube,
      material: 'PLA',
      infill: 15,
      walls: 2,
      layerHeight: 0.2,
      supports: 'none',
      copies: 1,
    });
    const withSupportTime = estimateFilament({
      positions: cube,
      material: 'PLA',
      infill: 15,
      walls: 2,
      layerHeight: 0.2,
      supports: 'tree',
      supportSeconds: 300,
      estimatedSeconds: 1200,
      copies: 1,
    });

    expect(noSupport.supportGrams).toBe(0);
    expect(withSupportTime.supportGrams).toBeGreaterThan(0);
    expect(withSupportTime.grams).toBeGreaterThan(noSupport.grams);
  });
});
