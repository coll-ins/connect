import assert from 'node:assert/strict';
import test from 'node:test';
import { holdDuringZoom } from '../src/components/maps/holdDuringZoom.js';

globalThis.getComputedStyle = (el) => el;
globalThis.DOMMatrixReadOnly ??= class { constructor(t) { this.a = Number(t.match(/matrix\(([\d.]+)/)[1]); } };

// A map that counts listeners the way Leaflet's `once` does (removed after firing).
function map() {
  const ls = [];
  return {
    _animatingZoom: true,
    _proxy: { transform: 'matrix(2, 0, 0, 2, 0, 0)' },
    project: ([lat, lng]) => ({ x: lng, y: -lat }),
    once(name, fn) { ls.push([name, fn]); },
    fire(name) { for (const l of ls.filter(([n]) => n === name)) { ls.splice(ls.indexOf(l), 1); l[1](); } },
    count: () => ls.length,
  };
}
function marker(m) {
  const icon = { style: { translate: '' } };
  return {
    _map: m, latlng: [0, 0], icon, moves: [],
    getElement() { return this._map ? icon : null; },
    getLatLng() { return this.latlng; },
    setLatLng(l) { this.moves.push(l); this.latlng = l; return this; },
    remove() { this._map = null; },
  };
}

test('a marker removed mid-zoom does not throw when the zoom ends', () => {
  const m = map();
  const mk = holdDuringZoom(marker(m));
  mk.setLatLng([-1, 3]);
  mk.remove();
  assert.doesNotThrow(() => m.fire('zoomend'));
});

test('rapid zoom in/out cycles never accumulate zoomend listeners', () => {
  const m = map();
  const mk = holdDuringZoom(marker(m));
  for (let i = 0; i < 200; i += 1) {
    m._animatingZoom = true;
    mk.setLatLng([-1, i]);
    mk.setLatLng([-1, i + 0.5]);
    m._animatingZoom = false;
    mk.setLatLng([-1, i + 1]);   // a move outside the zoom flushes the hold
    m.fire('zoomend');
  }
  assert.ok(m.count() <= 1, `${m.count()} dangling zoomend listeners`);
});
