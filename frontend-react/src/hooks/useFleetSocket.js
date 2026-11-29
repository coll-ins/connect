import { useEffect, useRef } from 'react';
import { API_HOST } from '../api';

/**
 * Listen on a stage-queue socket (`/ws/fleet/...`). The server only sends
 * nudges; callers reload over HTTP, and keep polling, so a dropped socket
 * never leaves the screen stale for long.
 */
export default function useFleetSocket(path, onMessage) {
  const handler = useRef(onMessage);
  useEffect(() => { handler.current = onMessage; });

  useEffect(() => {
    if (!path || typeof WebSocket === 'undefined') return undefined;
    let socket = null;
    let closed = false;
    let retry = null;
    let attempt = 0;

    const connect = () => {
      if (closed) return;
      const scheme = window.location.protocol === 'https:' ? 'wss' : 'ws';
      const host = import.meta.env.VITE_WS_HOST || API_HOST || window.location.host;
      try {
        socket = new WebSocket(`${scheme}://${host}${path}`);
      } catch {
        return;
      }
      socket.onopen = () => { attempt = 0; };
      socket.onmessage = (event) => {
        try {
          handler.current(JSON.parse(event.data));
        } catch {
          // A malformed frame must not break the page.
        }
      };
      socket.onclose = () => {
        if (closed) return;
        attempt += 1;
        retry = window.setTimeout(connect, Math.min(1000 * attempt, 10000));
      };
    };

    connect();
    return () => {
      closed = true;
      window.clearTimeout(retry);
      if (socket) {
        socket.onclose = null;
        socket.onmessage = null;
        try { socket.close(); } catch { /* already closed */ }
      }
    };
  }, [path]);
}
