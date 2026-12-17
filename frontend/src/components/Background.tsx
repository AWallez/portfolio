import { useEffect, useRef } from "react";
import { subscribeTheme } from "../hooks/useTheme";

export default function Background() {
  const canvasRef = useRef<HTMLCanvasElement>(null);

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const context = canvas.getContext("2d");
    if (!context) return;

    const cv = canvas;
    const ctx = context;

    if (matchMedia("(prefers-reduced-motion: reduce)").matches) return;

    let width = 0,
      height = 0,
      raf = 0;
    type P = { x: number; y: number; vx: number; vy: number };
    const points: P[] = [];
    // position du curseur (coordonnées viewport = coordonnées canvas, plein écran)
    const mouse = { x: -9999, y: -9999, active: false };
    const MOUSE_DIST = 190;

    // Couleur d'accent MISE EN CACHE : `getComputedStyle` force un recalcul de
    // style, on ne peut donc pas l'appeler à chaque frame (c'était le cas avant →
    // 60 lectures/seconde, et un vrai ralentissement pendant le fondu de thème,
    // où --accent est animée). On relit seulement quand le thème change.
    const readAccent = () =>
      getComputedStyle(document.documentElement)
        .getPropertyValue("--accent")
        .trim() || "#006e63";
    let color = readAccent();
    let isLight = !document.documentElement.classList.contains("dark");

    function resize() {
      const prevW = width || cv.clientWidth;
      const prevH = height || cv.clientHeight;

      width = cv.clientWidth;
      height = cv.clientHeight;
      cv.width = width * devicePixelRatio;
      cv.height = height * devicePixelRatio;
      ctx.setTransform(1, 0, 0, 1, 0, 0);
      ctx.scale(devicePixelRatio, devicePixelRatio);

      const count = Math.max(
        30,
        Math.min(140, Math.floor((width * height) / 18000)),
      );

      // repositionne proportionnellement les particules existantes (pas de saut)
      if (points.length > 0) {
        const sx = width / prevW;
        const sy = height / prevH;
        for (const p of points) {
          p.x *= sx;
          p.y *= sy;
        }
      }

      // ajuste le NOMBRE en temps réel
      if (points.length < count) {
        // il en manque → on en ajoute (positions aléatoires sur la nouvelle taille)
        const toAdd = count - points.length;
        for (let k = 0; k < toAdd; k++) {
          points.push({
            x: Math.random() * width,
            y: Math.random() * height,
            vx: (Math.random() - 0.5) * 0.3,
            vy: (Math.random() - 0.5) * 0.3,
          });
        }
      } else if (points.length > count) {
        // il y en a trop → on retire le surplus
        points.length = count;
      }
    }

    function draw() {
      ctx.clearRect(0, 0, width, height);
      const boost = isLight ? 1.8 : 1; // particules ~80% plus marquées en clair

      for (const p of points) {
        p.x += p.vx;
        p.y += p.vy;
        if (p.x < 0 || p.x > width) p.vx *= -1;
        if (p.y < 0 || p.y > height) p.vy *= -1;
      }

      for (let i = 0; i < points.length; i++) {
        for (let j = i + 1; j < points.length; j++) {
          const dx = points[i].x - points[j].x;
          const dy = points[i].y - points[j].y;
          const dist = Math.hypot(dx, dy);
          if (dist < 130) {
            ctx.strokeStyle = color;
            ctx.globalAlpha = (1 - dist / 130) * 0.3 * boost;
            ctx.lineWidth = 1.5;
            ctx.beginPath();
            ctx.moveTo(points[i].x, points[i].y);
            ctx.lineTo(points[j].x, points[j].y);
            ctx.stroke();
          }
        }
      }

      // connexions vers le curseur : plus marquées que les liens entre particules
      if (mouse.active) {
        for (const p of points) {
          const dx = p.x - mouse.x;
          const dy = p.y - mouse.y;
          const dist = Math.hypot(dx, dy);
          if (dist < MOUSE_DIST) {
            ctx.strokeStyle = color;
            ctx.globalAlpha = (1 - dist / MOUSE_DIST) * 0.55 * boost;
            ctx.lineWidth = 1.5;
            ctx.beginPath();
            ctx.moveTo(p.x, p.y);
            ctx.lineTo(mouse.x, mouse.y);
            ctx.stroke();
          }
        }
        ctx.globalAlpha = 1;
      }

      ctx.globalAlpha = 0.7 * boost;
      ctx.fillStyle = color;
      for (const p of points) {
        ctx.beginPath();
        ctx.arc(p.x, p.y, 2.5, 0, Math.PI * 2);
        ctx.fill();
      }
      ctx.globalAlpha = 1;

      raf = requestAnimationFrame(draw);
    }

    const onMove = (e: MouseEvent) => {
      mouse.x = e.clientX;
      mouse.y = e.clientY;
      mouse.active = true;
    };
    const onLeave = () => {
      mouse.active = false;
    };

    // met l'animation en pause quand l'onglet est caché (économie CPU/batterie)
    const onVisibility = () => {
      cancelAnimationFrame(raf);
      if (started && !document.hidden) raf = requestAnimationFrame(draw);
    };

    // bascule de thème → on relit la couleur et le clair/sombre (la bascule est
    // instantanée, la nouvelle valeur est donc disponible immédiatement)
    const unsubscribeTheme = subscribeTheme(() => {
      isLight = !document.documentElement.classList.contains("dark");
      color = readAccent();
    });

    // Démarrage différé : une fois la page chargée et le navigateur au repos.
    // Au chargement, le processeur a mieux à faire (afficher la page, exécuter
    // son code) ; les particules arrivent une fraction de seconde plus tard.
    let started = false;
    let cancelStart = () => {};
    const start = () => {
      if (started) return;
      started = true;
      resize();
      draw();
    };
    const whenIdle = () => {
      // (Safari n'a pas requestIdleCallback : un court délai le remplace)
      if (typeof window.requestIdleCallback === "function") {
        const id = window.requestIdleCallback(start, { timeout: 2000 });
        cancelStart = () => window.cancelIdleCallback(id);
      } else {
        const id = window.setTimeout(start, 500);
        cancelStart = () => window.clearTimeout(id);
      }
    };
    if (document.readyState === "complete") whenIdle();
    else window.addEventListener("load", whenIdle, { once: true });

    window.addEventListener("resize", resize);
    window.addEventListener("mousemove", onMove, { passive: true });
    document.addEventListener("mouseleave", onLeave);
    document.addEventListener("visibilitychange", onVisibility);
    return () => {
      cancelAnimationFrame(raf);
      window.removeEventListener("load", whenIdle);
      cancelStart();
      unsubscribeTheme();
      window.removeEventListener("resize", resize);
      window.removeEventListener("mousemove", onMove);
      document.removeEventListener("mouseleave", onLeave);
      document.removeEventListener("visibilitychange", onVisibility);
    };
  }, []);

  return (
    <div
      aria-hidden
      className="fixed inset-0 -z-10 overflow-hidden pointer-events-none"
    >
      {/* couche 1 : halos aurora (CSS) */}
      <div className="aurora aurora-1" />
      <div className="aurora aurora-2" />
      <div className="aurora aurora-3" />
      {/* grain qui efface les marches des halos (thème sombre, cf. index.css) */}
      <div className="grain" />

      {/* couche 2 : réseau de particules (canvas), par-dessus l'aurora */}
      <canvas ref={canvasRef} className="absolute inset-0 w-full h-full" />
    </div>
  );
}
