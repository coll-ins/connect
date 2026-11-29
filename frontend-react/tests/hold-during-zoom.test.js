import assert from 'node:assert/strict';
import test from 'node:test';
import { holdDuringZoom } from '../src/components/maps/holdDuringZoom.js';

// A map mid-zoom at 4 px per projected unit (the proxy is scaled by 2), with
// a projection that is just x = lng, y = -lat.
function fakeMap() {
  const handlers = {};
  return {
    _animatingZoom: true,
    _proxy: { transform: 'matrix(2, 0, 0, 2, 0, 0)' },
    project: ([lat, lng]) => ({ x: lng, y: -lat }),
    once: (name, fn) => { handlers[name] = fn; },
    fire: (name) => handlers[name]?.(),
  };
}

function fakeMarker(map) {
  const icon = { style: { translate: '' } };
  const moves = [];
  return {
    _map: map,
    latlng: [0, 0],
    moves,
    icon,
    getElement: () => icon,
    getLatLng() { return this.latlng; },
    setLatLng(latlng) { moves.push(latlng); this.latlng = latlng; return this; },
  };
}

globalThis.getComputedStyle = (el) => el;
globalThis.DOMMatrixReadOnly ??= class { constructor(t) { this.a = Number(t.match(/matrix\(([\d.]+)/)[1]); } };

test('a marker moved mid-zoom stays put and shifts its icon, then lands on its point', () => {
  const map = fakeMap();
  const marker = holdDuringZoom(fakeMarker(map));

  marker.setLatLng([-1, 3]);
  assert.deepEqual(marker.moves, [], 'no Leaflet move while the zoom animates');
  assert.equal(marker.icon.style.translate, '12px 4px');

  marker.setLatLng([-2, 5]);
  assert.equal(marker.icon.style.translate, '20px 8px');

  map._animatingZoom = false;
  map.fire('zoomend');
  assert.deepEqual(marker.moves, [[-2, 5]]);
  assert.equal(marker.icon.style.translate, '');
});

test('outside a zoom the marker moves straight away', () => {
  const map = fakeMap();
  map._animatingZoom = false;
  const marker = holdDuringZoom(fakeMarker(map));
  marker.setLatLng([-1, 3]);
  assert.deepEqual(marker.moves, [[-1, 3]]);
  assert.equal(holdDuringZoom(marker), marker, 'holding twice is harmless');
});

test('the held offset follows the zoom scale on every frame, not only on a new position', () => {
  const frames = [];
  globalThis.requestAnimationFrame = (fn) => { frames.push(fn); return frames.length; };
  globalThis.cancelAnimationFrame = () => {};
  try {
    const map = fakeMap();
    const marker = holdDuringZoom(fakeMarker(map));
    marker.setLatLng([-1, 3]);
    assert.equal(marker.icon.style.translate, '12px 4px');
    map._proxy.transform = 'matrix(4, 0, 0, 4, 0, 0)';   // the zoom animation moves on
    frames.shift()();
    assert.equal(marker.icon.style.translate, '24px 8px');
    map._animatingZoom = false;
    map.fire('zoomend');
    assert.equal(marker.icon.style.translate, '');
    assert.deepEqual(marker.moves, [[-1, 3]]);
  } finally {
    delete globalThis.requestAnimationFrame;
    delete globalThis.cancelAnimationFrame;
  }
});
