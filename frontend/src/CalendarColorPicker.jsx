import { useEffect, useRef, useState } from 'react';
import { Check, Pipette, RotateCcw } from 'lucide-react';
import {
  calendarColorPresets,
  calendarColors,
  calendarTextColor,
  hexToHsv,
  hexToRgb,
  hsvToHex,
  normalizeEventColor,
  parseHexInput,
  rgbToHex,
} from './calendarColors';

const clamp = (value, min, max) => Math.max(min, Math.min(max, value));

export default function CalendarColorPicker({
  value,
  kind = 'busy',
  previewTitle = '',
  previewTime = '',
  onChange,
}) {
  const defaultColor = calendarColors[kind] ?? calendarColors.busy;
  const customColor = normalizeEventColor(value);
  const effectiveColor = customColor ?? defaultColor;

  const [hsv, setHsv] = useState(() => hexToHsv(effectiveColor));
  const [hexDraft, setHexDraft] = useState(effectiveColor.toUpperCase());
  const lastEmittedRef = useRef(effectiveColor);
  const svRef = useRef(null);
  const hueRef = useRef(null);
  const draggingSvRef = useRef(false);
  const draggingHueRef = useRef(false);

  useEffect(() => {
    if (effectiveColor === lastEmittedRef.current) return;
    lastEmittedRef.current = effectiveColor;
    const next = hexToHsv(effectiveColor);
    setHsv((prev) => ({
      h: next.s === 0 || next.v === 0 ? prev.h : next.h,
      s: next.s,
      v: next.v,
    }));
    setHexDraft(effectiveColor.toUpperCase());
  }, [effectiveColor]);

  function emitHsv(nextHsv) {
    const clamped = {
      h: clamp(nextHsv.h, 0, 359.99),
      s: clamp(nextHsv.s, 0, 100),
      v: clamp(nextHsv.v, 0, 100),
    };
    const hex = hsvToHex(clamped.h, clamped.s, clamped.v);
    lastEmittedRef.current = hex;
    setHsv(clamped);
    setHexDraft(hex.toUpperCase());
    onChange(hex);
  }

  function emitHex(hex) {
    const normalized = normalizeEventColor(hex);
    if (!normalized) return;
    const next = hexToHsv(normalized);
    lastEmittedRef.current = normalized;
    setHsv((prev) => ({
      h: next.s === 0 || next.v === 0 ? prev.h : next.h,
      s: next.s,
      v: next.v,
    }));
    setHexDraft(normalized.toUpperCase());
    onChange(normalized);
  }

  function pickSvFromPointer(event) {
    const box = svRef.current?.getBoundingClientRect();
    if (!box || box.width <= 0 || box.height <= 0) return;
    const s = clamp(((event.clientX - box.left) / box.width) * 100, 0, 100);
    const v = clamp((1 - (event.clientY - box.top) / box.height) * 100, 0, 100);
    emitHsv({ h: hsv.h, s, v });
  }

  function pickHueFromPointer(event) {
    const box = hueRef.current?.getBoundingClientRect();
    if (!box || box.width <= 0) return;
    const h = clamp(((event.clientX - box.left) / box.width) * 360, 0, 359.99);
    emitHsv({ h, s: hsv.s, v: hsv.v });
  }

  function handleSvKeyDown(event) {
    const step = event.shiftKey ? 10 : 2;
    if (event.key === 'ArrowLeft') {
      event.preventDefault();
      emitHsv({ ...hsv, s: hsv.s - step });
    } else if (event.key === 'ArrowRight') {
      event.preventDefault();
      emitHsv({ ...hsv, s: hsv.s + step });
    } else if (event.key === 'ArrowUp') {
      event.preventDefault();
      emitHsv({ ...hsv, v: hsv.v + step });
    } else if (event.key === 'ArrowDown') {
      event.preventDefault();
      emitHsv({ ...hsv, v: hsv.v - step });
    }
  }

  function handleHueKeyDown(event) {
    const step = event.shiftKey ? 15 : 3;
    if (event.key === 'ArrowLeft' || event.key === 'ArrowDown') {
      event.preventDefault();
      emitHsv({ ...hsv, h: (hsv.h - step + 360) % 360 });
    } else if (event.key === 'ArrowRight' || event.key === 'ArrowUp') {
      event.preventDefault();
      emitHsv({ ...hsv, h: (hsv.h + step) % 360 });
    }
  }

  async function pickFromScreen() {
    if (typeof window === 'undefined' || !('EyeDropper' in window)) return;
    try {
      const dropper = new window.EyeDropper();
      const result = await dropper.open();
      if (result?.sRGBHex) emitHex(result.sRGBHex);
    } catch {
      // Пользователь отменил выбор пипеткой.
    }
  }

  const rgb = hexToRgb(effectiveColor);
  const pureHueHex = hsvToHex(hsv.h, 100, 100);
  const previewTextColor = calendarTextColor(effectiveColor);
  const supportsEyeDropper = typeof window !== 'undefined' && 'EyeDropper' in window;

  return (
    <div className="border border-[#2A2A2A] bg-[#0D0D0D] p-2.5 flex flex-col gap-2.5">
      {/* Live preview + reset / eyedropper */}
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div
          className="h-7 max-md:h-8 px-2.5 border border-white/15 flex items-center gap-2 text-[12px] min-w-0 flex-1"
          style={{ background: effectiveColor, color: previewTextColor }}
        >
          {previewTime && <span className="tabular-nums opacity-85 shrink-0">{previewTime}</span>}
          <span className="truncate font-medium">{previewTitle?.trim() || 'Пример события'}</span>
        </div>
        <div className="flex items-center gap-1.5 shrink-0">
          {supportsEyeDropper && (
            <button
              type="button"
              title="Пипетка (выбрать цвет с экрана)"
              aria-label="Выбрать цвет с экрана"
              onClick={pickFromScreen}
              className="h-7 w-7 max-md:h-9 max-md:w-9 grid place-items-center border border-[#303030] bg-[#111111] text-[#929292] hover:text-[#EAEAEA] hover:bg-[#191919] cursor-pointer"
            >
              <Pipette className="h-3.5 w-3.5" />
            </button>
          )}
          <button
            type="button"
            onClick={() => onChange(null)}
            aria-pressed={!customColor}
            className={`h-7 max-md:h-9 px-2 border text-[12px] inline-flex items-center gap-1.5 cursor-pointer transition-colors ${
              !customColor
                ? 'border-[#7F49B4] bg-[#1B1523] text-[#EAEAEA]'
                : 'border-[#303030] bg-[#111111] text-[#929292] hover:text-[#EAEAEA] hover:bg-[#191919]'
            }`}
          >
            {customColor ? (
              <RotateCcw className="h-3 w-3 shrink-0" />
            ) : (
              <span className="h-2.5 w-2.5 border border-white/25 shrink-0" style={{ background: defaultColor }} />
            )}
            <span>По типу</span>
          </button>
        </div>
      </div>

      {/* 2D Saturation / Brightness canvas */}
      <div
        ref={svRef}
        role="application"
        tabIndex={0}
        aria-label="Насыщенность и яркость цвета"
        className="relative h-[136px] max-md:h-[148px] w-full border border-[#303030] cursor-crosshair touch-none select-none focus:outline-none focus:border-[#7F49B4]"
        style={{
          backgroundColor: pureHueHex,
          backgroundImage: 'linear-gradient(to top, #000000, transparent), linear-gradient(to right, #ffffff, transparent)',
        }}
        onKeyDown={handleSvKeyDown}
        onPointerDown={(event) => {
          event.preventDefault();
          draggingSvRef.current = true;
          event.currentTarget.setPointerCapture(event.pointerId);
          pickSvFromPointer(event);
        }}
        onPointerMove={(event) => {
          if (!draggingSvRef.current) return;
          if (event.pointerType === 'mouse' && event.buttons === 0) {
            draggingSvRef.current = false;
            return;
          }
          pickSvFromPointer(event);
        }}
        onPointerUp={() => { draggingSvRef.current = false; }}
        onPointerCancel={() => { draggingSvRef.current = false; }}
      >
        <span
          className="pointer-events-none absolute h-3.5 w-3.5 -translate-x-1/2 -translate-y-1/2 border-2 border-white shadow-[0_0_0_1px_rgba(0,0,0,0.85)]"
          style={{
            left: `${hsv.s}%`,
            top: `${100 - hsv.v}%`,
            background: effectiveColor,
          }}
        />
      </div>

      {/* 360° Hue spectrum bar */}
      <div
        ref={hueRef}
        role="slider"
        tabIndex={0}
        aria-label="Оттенок"
        aria-valuemin={0}
        aria-valuemax={360}
        aria-valuenow={Math.round(hsv.h)}
        className="relative h-4 max-md:h-6 w-full border border-[#303030] cursor-ew-resize touch-none select-none focus:outline-none focus:border-[#7F49B4]"
        style={{
          background: 'linear-gradient(to right, #ff0000 0%, #ffff00 17%, #00ff00 33%, #00ffff 50%, #0000ff 67%, #ff00ff 83%, #ff0000 100%)',
        }}
        onKeyDown={handleHueKeyDown}
        onPointerDown={(event) => {
          event.preventDefault();
          draggingHueRef.current = true;
          event.currentTarget.setPointerCapture(event.pointerId);
          pickHueFromPointer(event);
        }}
        onPointerMove={(event) => {
          if (!draggingHueRef.current) return;
          if (event.pointerType === 'mouse' && event.buttons === 0) {
            draggingHueRef.current = false;
            return;
          }
          pickHueFromPointer(event);
        }}
        onPointerUp={() => { draggingHueRef.current = false; }}
        onPointerCancel={() => { draggingHueRef.current = false; }}
      >
        <span
          className="pointer-events-none absolute top-0 bottom-0 w-2 -translate-x-1/2 border border-white shadow-[0_0_0_1px_rgba(0,0,0,0.85)]"
          style={{
            left: `${(hsv.h / 360) * 100}%`,
            background: pureHueHex,
          }}
        />
      </div>

      {/* HEX + RGB exact inputs */}
      <div className="grid grid-cols-[minmax(0,1.4fr)_repeat(3,minmax(0,1fr))] gap-1.5">
        <label className="flex flex-col gap-0.5 min-w-0">
          <span className="text-[10px] uppercase tracking-wider text-[#7D7D7D]">HEX</span>
          <input
            type="text"
            spellCheck={false}
            maxLength={7}
            value={hexDraft}
            onChange={(event) => {
              const raw = event.currentTarget.value.toUpperCase();
              setHexDraft(raw);
              const parsed = parseHexInput(raw, { allowShort: false });
              if (parsed) emitHex(parsed);
            }}
            onBlur={() => {
              const parsed = parseHexInput(hexDraft, { allowShort: true });
              if (parsed) emitHex(parsed);
              else setHexDraft(effectiveColor.toUpperCase());
            }}
            onKeyDown={(event) => {
              if (event.key === 'Enter') {
                event.preventDefault();
                const parsed = parseHexInput(hexDraft, { allowShort: true });
                if (parsed) emitHex(parsed);
                else setHexDraft(effectiveColor.toUpperCase());
              }
            }}
            className="h-7 max-md:h-9 w-full min-w-0 rounded-none bg-[#111111] border border-[#303030] px-2 text-[12px] max-md:text-[14px] font-mono tabular-nums text-[#EAEAEA] focus:border-[#7F49B4] focus:outline-none"
          />
        </label>
        {[
          { key: 'r', label: 'R' },
          { key: 'g', label: 'G' },
          { key: 'b', label: 'B' },
        ].map(({ key, label }) => (
          <label key={key} className="flex flex-col gap-0.5 min-w-0">
            <span className="text-[10px] uppercase tracking-wider text-[#7D7D7D]">{label}</span>
            <input
              type="number"
              min={0}
              max={255}
              value={rgb[key]}
              onChange={(event) => {
                const nextVal = clamp(Number(event.currentTarget.value) || 0, 0, 255);
                const nextRgb = { ...rgb, [key]: nextVal };
                emitHex(rgbToHex(nextRgb.r, nextRgb.g, nextRgb.b));
              }}
              className="h-7 max-md:h-9 w-full min-w-0 rounded-none bg-[#111111] border border-[#303030] px-2 text-[12px] max-md:text-[14px] tabular-nums text-[#EAEAEA] focus:border-[#7F49B4] focus:outline-none"
            />
          </label>
        ))}
      </div>

      {/* Quick preset swatches */}
      <div className="grid grid-cols-6 sm:grid-cols-12 gap-1">
        {calendarColorPresets.map((preset) => {
          const selected = customColor === preset.value;
          return (
            <button
              key={preset.value}
              type="button"
              title={preset.label}
              aria-label={preset.label}
              aria-pressed={selected}
              onClick={() => emitHex(preset.value)}
              className={`h-6 max-md:h-8 w-full grid place-items-center border cursor-pointer transition-transform ${
                selected ? 'border-[#EAEAEA] scale-105 z-[1]' : 'border-white/15 hover:border-white/50'
              }`}
              style={{ background: preset.value, color: calendarTextColor(preset.value) }}
            >
              {selected && <Check className="h-3 w-3" />}
            </button>
          );
        })}
      </div>
    </div>
  );
}
