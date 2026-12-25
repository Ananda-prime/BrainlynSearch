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

    const MORPH_SLIDES = [
        '<span class="wd-morph-line">Beyond Search.</span><span class="wd-morph-line">Into <span class="wd-morph-gold">Legal Intelligence.</span></span>',
        '<span class="wd-morph-line">Every Record. Every Connection.</span><span class="wd-morph-line"><span class="wd-morph-gold">One Search.</span></span>',
        '<span class="wd-morph-line">Smarter Legal Search.</span><span class="wd-morph-line"><span class="wd-morph-gold">Deeper Insights.</span></span>',
        '<span class="wd-morph-line">Your Gateway to</span><span class="wd-morph-line"><span class="wd-morph-gold">Global Legal Intelligence.</span></span>',
        '<span class="wd-morph-line">Search People. Investigate Entities.</span><span class="wd-morph-line"><span class="wd-morph-gold">Discover the Records.</span></span>',
    ];

    const MORPH_DURATION_MS = 980; // Smooth liquid-light coalescence duration

    const STAGES = [
        { arcProg: 0.03, moveMs: 850, sniffMs: 360, readHoldMs: 2100, globeGlow: false },
        { arcProg: 0.27, moveMs: 950, sniffMs: 360, readHoldMs: 2100, globeGlow: false },
        { arcProg: 0.51, moveMs: 950, sniffMs: 380, readHoldMs: 2100, globeGlow: false },
        { arcProg: 0.75, moveMs: 950, sniffMs: 360, readHoldMs: 2200, globeGlow: true  },
        { arcProg: 1.00, moveMs: 950, sniffMs: 400, readHoldMs: 2400, globeGlow: false },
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
        const morphStageEl = document.getElementById('wdMorphStage');
        const morphOutEl = document.getElementById('wdMorphOut');
        const morphInEl = document.getElementById('wdMorphIn');
        const cpBadgeEl = document.getElementById('wdCpBadge');

        const cpNodes = Array.from(root.querySelectorAll('.wd-cp-node'));
        const pills = Array.from(root.querySelectorAll('.wd-step-pill'));

        if (!arcPath || !arcActive || cpNodes.length < 5) {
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

        let morphRafId = null;

        function cancelMorph() {
            if (morphRafId !== null) {
                cancelAnimationFrame(morphRafId);
                morphRafId = null;
            }
        }

        function showStageTagline(idx, options) {
            const opts = options || {};
            const instant = Boolean(opts.instant);
            const onTyped = opts.onTyped;
            const nextHtml = MORPH_SLIDES[idx] || MORPH_SLIDES[0];

            pills.forEach((p, i) => {
                p.classList.toggle('is-visited', i < idx);
                p.classList.toggle('is-active', i === idx);
            });

            cancelMorph();

            if (!morphStageEl || !morphOutEl || !morphInEl) {
                activeSlide = idx;
                if (onTyped) onTyped();
                return;
            }

            if (instant || activeSlide === -1 || activeSlide === idx) {
                morphStageEl.classList.remove('is-morphing');
                morphInEl.innerHTML = nextHtml;
                morphInEl.style.filter = '';
                morphInEl.style.opacity = '1';
                morphOutEl.innerHTML = '';
                morphOutEl.style.filter = '';
                morphOutEl.style.opacity = '0';
                activeSlide = idx;
                if (onTyped) onTyped();
                return;
            }

            // Prepare liquid-light optical morph from current active text -> next text
            morphOutEl.innerHTML = MORPH_SLIDES[activeSlide] || morphInEl.innerHTML;
            morphInEl.innerHTML = nextHtml;
            morphStageEl.classList.add('is-morphing');
            activeSlide = idx;

            const start = performance.now();
            function stepMorph(now) {
                if (destroyed) {
                    morphRafId = null;
                    return;
                }
                const rawT = Math.min(1, (now - start) / MORPH_DURATION_MS);
                // Smooth ease-in-out curve for organic coalescence
                const f = rawT < 0.5 ? 2 * rawT * rawT : 1 - Math.pow(-2 * rawT + 2, 2) / 2;
                const inv = 1 - f;

                const inBlur = f > 0.001 ? Math.min(8 / f - 8, 22) : 22;
                const outBlur = inv > 0.001 ? Math.min(8 / inv - 8, 22) : 22;

                morphInEl.style.filter = `blur(${inBlur.toFixed(2)}px)`;
                morphInEl.style.opacity = `${Math.pow(f, 0.42).toFixed(3)}`;

                morphOutEl.style.filter = `blur(${outBlur.toFixed(2)}px)`;
                morphOutEl.style.opacity = `${Math.pow(inv, 0.42).toFixed(3)}`;

                if (rawT < 1) {
                    morphRafId = requestAnimationFrame(stepMorph);
                } else {
                    morphRafId = null;
                    morphStageEl.classList.remove('is-morphing');
                    morphInEl.style.filter = '';
                    morphInEl.style.opacity = '1';
                    morphOutEl.style.filter = '';
                    morphOutEl.style.opacity = '0';
                    morphOutEl.innerHTML = '';
                    if (onTyped) onTyped();
                }
            }
            morphRafId = requestAnimationFrame(stepMorph);
        }

        // Allow clicking any pill to trigger an immediate liquid morph to that stage
        pills.forEach((pill, i) => {
            pill.addEventListener('click', () => {
                clearAll();
                cancelMorph();
                if (globeArt) globeArt.classList.toggle('is-global-stage', Boolean(STAGES[i].globeGlow));
                setArcProgress(STAGES[i].arcProg);
                setSniffingState(true, i);
                activateCheckpoint(i);
                showStageTagline(i, {
                    force: true,
                    onTyped: () => {
                        setSafeTimeout(() => {
                            setSniffingState(false, null);
                            runStage(i < STAGES.length - 1 ? i + 1 : 0);
                        }, STAGES[i].readHoldMs);
                    },
                });
            });
        });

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
