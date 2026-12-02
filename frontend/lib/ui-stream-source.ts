/**
 * Server-side helper loading `backend/app/ui_stream.py` for Architect X-Ray.
 *
 * Reads the live Python SSE adapter from disk during SSR so `ProtocolXRay` and
 * `InspectorDrawer` can map captured wire frames directly to the exact Python
 * lines that emitted them, with a safe fallback string if running isolated.
 */
import fs from 'node:fs';
import path from 'node:path';

export function loadUiStreamSource(): string {
  const candidates = [
    path.resolve(process.cwd(), '..', 'backend', 'app', 'ui_stream.py'),
    path.resolve(process.cwd(), 'backend', 'app', 'ui_stream.py'),
  ];

  for (const candidatePath of candidates) {
    try {
      // The path is outside this package, so the bundler is told not to trace it;
      // `outputFileTracingIncludes` in next.config.mjs ships exactly this one file.
      if (fs.existsSync(/*turbopackIgnore: true*/ candidatePath)) {
        return fs.readFileSync(/*turbopackIgnore: true*/ candidatePath, 'utf8');
      }
    } catch {
      // Try next candidate path
    }
  }

  return '# backend/app/ui_stream.py will load automatically when available.\n';
}
