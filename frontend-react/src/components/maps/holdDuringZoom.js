// While Leaflet animates a zoom, every marker rides a CSS transition to its
// end point. Moving a marker then restarts that transition, so a driving bus
// trails off its road until the zoom ends. A held marker stays put while the
// map zooms and its icon is shifted (CSS `translate`, which the transition
// does not touch) by how far it has moved, at the map's current scale. When
// the zoom ends it goes to its real point.

// Map pixels per zoom-0 projected unit right now. Leaflet scales its proxy
// element by 2^(zoom - 1) on the same transition as every layer, so this
// follows the zoom animation frame by frame. Null when nothing is animating.
export function animatedScale(map) {
  const proxy = map?._animatingZoom ? map._proxy : null;
  if (!proxy) return null;
  const { transform } = getComputedStyle(proxy);
  if (!transform || transform === 'none') return null;
  return new DOMMatrixReadOnly(transform).a * 2;
}

export function holdDuringZoom(marker) {
  if (!marker || marker.heldDuringZoom) return marker;
  const move = marker.setLatLng;
  let pending = null;
  let frame = 0;

  // The scale changes on every frame of the zoom, so the offset is recomputed
  // each frame, not only when a new position arrives.
  const place = () => {
    const map = marker._map;
    const icon = marker.getElement?.();
    const scale = animatedScale(map);
    if (!pending || !icon || !scale) return;
    const from = map.project(marker.getLatLng(), 0);
    const to = map.project(pending, 0);
    icon.style.translate = `${(to.x - from.x) * scale}px ${(to.y - from.y) * scale}px`;
  };
  const tick = () => {
    place();
    frame = pending ? globalThis.requestAnimationFrame?.(tick) ?? 0 : 0;
  };

  const release = () => {
    const latlng = pending;
    pending = null;
    if (frame) globalThis.cancelAnimationFrame?.(frame);
    frame = 0;
    const icon = marker.getElement?.();
    if (icon) icon.style.translate = '';
    if (latlng) move.call(marker, latlng);
  };

  marker.setLatLng = function setLatLng(latlng) {
    const map = this._map;
    const icon = this.getElement?.();
    const scale = icon ? animatedScale(map) : null;
    if (!scale) {
      if (pending) release();
      return move.call(this, latlng);
    }
    if (!pending) map.once('zoomend', release);
    pending = latlng;
    place();
    if (!frame) frame = globalThis.requestAnimationFrame?.(tick) ?? 0;
    return this;
  };
  marker.heldDuringZoom = true;
  return marker;
}
