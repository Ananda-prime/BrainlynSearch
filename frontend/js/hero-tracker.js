/**
 * Watch Dog AI — Studio HD Hero 5-Stage Tracking Controller
 * Pairs the high-resolution German Shepherd + Holographic Legal Globe artwork
 * with 5 crisp vector circular icon checkpoints, progressive cyan-to-gold arc,
 * nose scanning ripples, signal beam, and sequential single-tagline reveals (~18s loop).
 */
(function () {
    'use strict';

    // Exact centers of the 5 vector checkpoints in viewBox="0 0 560 315"
    const CP_COORDS = [
        { x: 452, y: 38  }, // CP 1: Magnifier
        { x: 492, y: 94  }, // CP 2: Network Nodes
        { x: 508, y: 158 }, // CP 3: Analytics Bars
        { x: 492, y: 222 }, // CP 4: Global Grid
        { x: 452, y: 278 }, // CP 5: Document + Search
    ];

    // German Shepherd nose / glowing scent focal point in viewBox="0 0 560 315"
    const NOSE_ORIGIN = { x: 224, y: 282 };

    const STAGE_LABELS = [
        'Stage 01 · Signal Detection',
        'Stage 02 · Record Tracking',
        'Stage 03 · Deep Insights',
        'Stage 04 · Global Intelligence',
        'Stage 05 · Entity Discovery',
    ];

    const CP_BADGE_LABELS = [
        'Signal Detection',
        'Record Tracking',
        'Deep Insights',
        'Global Intelligence',
        'Entity Discovery',
    ];

    const CHAR_TYPE_MS = 48; // Smooth character-by-character print speed for yellow tagline

    const STAGES = [
        { arcProg: 0.03, moveMs: 900,  sniffMs: 420, readHoldMs: 1350, globeGlow: false },
        { arcProg: 0.27, moveMs: 1050, sniffMs: 420, readHoldMs: 1350, globeGlow: false },
        { arcProg: 0.51, moveMs: 1050, sniffMs: 450, readHoldMs: 1350, globeGlow: false },
        { arcProg: 0.75, moveMs: 1050, sniffMs: 420, readHoldMs: 1450, globeGlow: true  },
        { arcProg: 1.00, moveMs: 1050, sniffMs: 480, readHoldMs: 1800, globeGlow: false },
    ];

    function easeInOutCubic(t) {
        return t < 0.5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2;
    }

    function initHeroTracker() {
        const root = document.getElementById('wdHeroTracker');
        if (!root) return;

        const globeArt = document.getElementById('wdGlobeArt');
        const shepherdArt = document.getElementById('wdShepherdArt');
        const arcPath = document.getElementById('wdArcPath');
        const arcActive = document.getElementById('wdArcActive');
        const arcPulseDot = document.getElementById('wdArcPulseDot');
        const trackBeam = document.getElementById('wdTrackBeam');
        const noseRipple1 = document.getElementById('wdNoseRipple1');
        const noseRipple2 = document.getElementById('wdNoseRipple2');
        const stageLabelEl = document.getElementById('wdStageLabel');
        const cpBadgeEl = document.getElementById('wdCpBadge');

        const cpNodes = Array.from(root.querySelectorAll('.wd-cp-node'));
        const slides = Array.from(root.querySelectorAll('.wd-tagline-slide'));
        const pills = Array.from(root.querySelectorAll('.wd-step-pill'));

        // Cache original yellow phrase text for deterministic character-by-character typing
        slides.forEach((slide) => {
            const goldEl = slide.querySelector('.wd-tagline-gold');
            if (goldEl && !goldEl.dataset.fullText) {
                goldEl.dataset.fullText = goldEl.textContent || '';
                goldEl.textContent = '';
            }
        });

        if (!arcPath || !arcActive || cpNodes.length < 5 || slides.length < 5) {
            return;
        }

        const arcLen = arcPath.getTotalLength();
        arcActive.style.strokeDasharray = `${arcLen}`;
        arcActive.style.strokeDashoffset = `${arcLen}`;

        let rafId = null;
        let timers = [];
        let destroyed = false;
        let curArcProg = 0.0;
        let activeSlide = -1;

        function setSafeTimeout(fn, ms) {
            const id = window.setTimeout(() => {
                timers = timers.filter(t => t !== id);
                if (!destroyed) fn();
            }, ms);
            timers.push(id);
            return id;
        }

        function clearAll() {
            if (rafId !== null) {
                cancelAnimationFrame(rafId);
                rafId = null;
            }
            timers.forEach(id => clearTimeout(id));
            timers = [];
        }

        function setArcProgress(prog) {
            const clamped = Math.max(0, Math.min(1, prog));
            arcActive.style.strokeDashoffset = `${(arcLen * (1 - clamped)).toFixed(2)}`;
            if (arcPulseDot) {
                const pt = arcPath.getPointAtLength(arcLen * clamped);
                arcPulseDot.setAttribute('cx', pt.x.toFixed(1));
                arcPulseDot.setAttribute('cy', pt.y.toFixed(1));
            }
            curArcProg = clamped;
        }

        function setSniffingState(active, targetIdx) {
            if (shepherdArt) shepherdArt.classList.toggle('is-sniffing', active);
            if (noseRipple1) noseRipple1.classList.toggle('is-active', active);
            if (noseRipple2) noseRipple2.classList.toggle('is-active', active);
            if (trackBeam) {
                if (active && targetIdx !== null) {
                    const cp = CP_COORDS[targetIdx];
                    // Smooth curved quadratic beam from nose scent trail to active checkpoint
                    const ctrlX = (NOSE_ORIGIN.x + cp.x) * 0.5 + 36;
                    const ctrlY = Math.max(NOSE_ORIGIN.y, cp.y) - 18;
                    trackBeam.setAttribute(
                        'd',
                        `M ${NOSE_ORIGIN.x} ${NOSE_ORIGIN.y} Q ${ctrlX.toFixed(1)} ${ctrlY.toFixed(1)}, ${cp.x} ${cp.y}`
                    );
                    trackBeam.classList.add('is-visible');
                } else {
                    trackBeam.classList.remove('is-visible');
                }
            }
        }

        function typeGoldText(slideEl, instant, onComplete) {
            const goldEl = slideEl ? slideEl.querySelector('.wd-tagline-gold') : null;
            if (!goldEl) {
                if (onComplete) onComplete();
                return;
            }
            const fullText = goldEl.dataset.fullText || goldEl.textContent || '';
            if (instant || !fullText) {
                goldEl.classList.remove('is-typing');
                goldEl.textContent = fullText;
                if (onComplete) onComplete();
                return;
            }

            goldEl.textContent = '';
            goldEl.classList.add('is-typing');
            let charIdx = 0;

            function step() {
                if (destroyed) return;
                charIdx += 1;
                goldEl.textContent = fullText.slice(0, charIdx);
                if (charIdx < fullText.length) {
                    setSafeTimeout(step, CHAR_TYPE_MS);
                } else {
                    goldEl.classList.remove('is-typing');
                    if (onComplete) onComplete();
                }
            }
            setSafeTimeout(step, 140);
        }

        function showStageTagline(idx, options) {
            const opts = options || {};
            const instant = Boolean(opts.instant);
            const onTyped = opts.onTyped;

            if (activeSlide === idx && !opts.force) {
                if (onTyped) onTyped();
                return;
            }
            const hadActive = activeSlide !== -1;
            slides.forEach((el) => {
                const g = el.querySelector('.wd-tagline-gold');
                if (g) g.classList.remove('is-typing');
                if (el.classList.contains('is-active')) {
                    el.classList.remove('is-active');
                    el.classList.add('is-exiting');
                    el.setAttribute('aria-hidden', 'true');
                }
            });
            pills.forEach((p, i) => {
                p.classList.toggle('is-visited', i < idx);
                p.classList.toggle('is-active', i === idx);
            });
            if (stageLabelEl && STAGE_LABELS[idx]) {
                stageLabelEl.textContent = STAGE_LABELS[idx];
            }
            activeSlide = idx;

            const reveal = () => {
                slides.forEach((el, i) => {
                    el.classList.remove('is-exiting');
                    if (i === idx) {
                        const g = el.querySelector('.wd-tagline-gold');
                        if (g && !instant) g.textContent = '';
                        el.classList.add('is-active');
                        el.setAttribute('aria-hidden', 'false');
                        typeGoldText(el, instant, onTyped);
                    } else {
                        el.classList.remove('is-active');
                        el.setAttribute('aria-hidden', 'true');
                    }
                });
            };
            if (hadActive && !instant) {
                setSafeTimeout(reveal, 260);
            } else {
                reveal();
            }
        }

        function activateCheckpoint(idx) {
            cpNodes.forEach((node, i) => {
                node.classList.toggle('is-visited', i < idx);
                node.classList.toggle('is-active', i === idx);
            });
            if (cpBadgeEl && CP_COORDS[idx] && CP_BADGE_LABELS[idx]) {
                const cp = CP_COORDS[idx];
                cpBadgeEl.textContent = CP_BADGE_LABELS[idx];
                cpBadgeEl.style.left = `calc(${((cp.x / 560) * 100).toFixed(2)}% + 26px)`;
                cpBadgeEl.style.top = `${((cp.y / 315) * 100).toFixed(2)}%`;
                cpBadgeEl.classList.add('is-visible');
            }
        }

        // Static fallback for prefers-reduced-motion
        const reduced = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
        if (reduced) {
            setArcProgress(1.0);
            if (arcPulseDot) arcPulseDot.style.opacity = '0';
            cpNodes.forEach((n, i) => {
                n.classList.add('is-visited');
                if (i === 0) n.classList.add('is-active');
            });
            activateCheckpoint(0);
            showStageTagline(0, { instant: true });
            return;
        }

        function animateArcTo(targetProg, durationMs, onDone) {
            const fromProg = curArcProg;
            const start = performance.now();
            setSniffingState(false, null);

            function frame(now) {
                if (destroyed) return;
                const rawT = Math.min(1, (now - start) / durationMs);
                const eased = easeInOutCubic(rawT);
                setArcProgress(fromProg + (targetProg - fromProg) * eased);

                if (rawT < 1) {
                    rafId = requestAnimationFrame(frame);
                } else {
                    rafId = null;
                    setArcProgress(targetProg);
                    onDone();
                }
            }
            rafId = requestAnimationFrame(frame);
        }

        function runStage(idx) {
            if (destroyed) return;
            const st = STAGES[idx];

            if (globeArt) {
                globeArt.classList.toggle('is-global-stage', Boolean(st.globeGlow));
            }

            if (idx === 0) setArcProgress(0.0);

            animateArcTo(st.arcProg, st.moveMs, () => {
                setSniffingState(true, idx);
                activateCheckpoint(idx);

                setSafeTimeout(() => {
                    showStageTagline(idx, {
                        force: true,
                        onTyped: () => {
                            setSafeTimeout(() => {
                                setSniffingState(false, null);

                                if (idx < STAGES.length - 1) {
                                    runStage(idx + 1);
                                } else {
                                    // Smooth fade-reset of trail & restart cycle
                                    setSafeTimeout(() => {
                                        if (globeArt) globeArt.classList.remove('is-global-stage');
                                        cpNodes.forEach(n => n.classList.remove('is-active', 'is-visited'));
                                        setArcProgress(0.0);
                                        activeSlide = -1;
                                        runStage(0);
                                    }, 500);
                                }
                            }, st.readHoldMs);
                        },
                    });
                }, st.sniffMs);
            });
        }

        function restartFromStart() {
            destroyed = false;
            clearAll();
            if (globeArt) globeArt.classList.remove('is-global-stage');
            setSniffingState(false, null);
            cpNodes.forEach(n => n.classList.remove('is-active', 'is-visited'));
            if (cpBadgeEl) cpBadgeEl.classList.remove('is-visible');
            activeSlide = -1;
            setArcProgress(0.0);
            runStage(0);
        }

        function onVisibilityChange() {
            if (document.hidden) {
                clearAll();
            } else {
                restartFromStart();
            }
        }

        function onPageHide() {
            // Pause timers when navigating away (browser may store page in bfcache)
            destroyed = true;
            clearAll();
        }

        function onPageShow(event) {
            // Resume animation cleanly when returning via browser Back/Forward (bfcache restore)
            if (event.persisted || destroyed) {
                restartFromStart();
            }
        }

        document.addEventListener('visibilitychange', onVisibilityChange);
        window.addEventListener('pagehide', onPageHide);
        window.addEventListener('pageshow', onPageShow);

        // Start Stage 1 cleanly so arc, checkpoint badge, and yellow typewriter stay in sync
        setArcProgress(0.0);
        runStage(0);
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', initHeroTracker);
    } else {
        initHeroTracker();
    }
})();
