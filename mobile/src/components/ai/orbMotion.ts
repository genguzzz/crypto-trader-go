// Motion of the floating AI orb. The same file lives in bookhub, mediahub and OKX Helper, so the orb moves the
// same way in all three apps; change them together.
//
// - Exit: the moment the orb opens the assistant sheet (orbExit) or the page hides it, it shrinks and fades out
//   (170 ms, ease-in), while the sheet rises.
// - Enter: when it may show again it waits for the sheet / full-screen page to finish leaving (ENTER_DELAY), then
//   pops in with a small overshoot (spring). The first appearance after launch has no delay.
// - Move: between "above the tab bar, centred" and "bottom-right corner, a little smaller", x, y and size spring
//   together; nothing jumps.
//
// The state is module-level on purpose: the orb's component can be re-created while the motion runs (mediahub
// re-attaches its FullWindowOverlay per page to stay above native sheets), and a component-level value would
// restart in its final state on each mount, which made the orb pop in and out without animation.
import { Animated, Easing, Platform, useWindowDimensions } from "react-native";
import { useEffect } from "react";

const native = Platform.OS !== "web";
const ENTER_DELAY = 280; // about the time an iOS sheet takes to slide away
const TAB_BAR = 49 - 4; // above the system tab bar (≈ 49 pt)
const CORNER_SCALE = 0.86;
const CORNER_GAP = 10;

const vis = new Animated.Value(0); // 0 gone, 1 shown (overshoots a little on enter)
const pos = new Animated.ValueXY({ x: 0, y: 0 });
const place = new Animated.Value(1); // size for the position (1 docked, CORNER_SCALE in the corner)
let placed = false;
let shown = false;
let launched = false;
let enterTimer: ReturnType<typeof setTimeout> | undefined;

/** Hide the orb now (it is opening the assistant sheet); it comes back once the page that hid it goes away. */
export function orbExit() {
  clearTimeout(enterTimer);
  if (!shown) return;
  shown = false;
  Animated.timing(vis, { toValue: 0, duration: 170, easing: Easing.in(Easing.cubic), useNativeDriver: native }).start();
}

function enter(delay: number) {
  clearTimeout(enterTimer);
  shown = true;
  const run = () => Animated.spring(vis, { toValue: 1, damping: 13, stiffness: 210, mass: 0.9, useNativeDriver: native }).start();
  if (delay > 0) enterTimer = setTimeout(run, delay);
  else run();
}

/**
 * The orb's wrapper style. `docked`: centred above the tab bar (tab screens), otherwise the bottom-right corner.
 * `bottom`: distance of the resting spot from the bottom of the window (safe area included).
 */
export function useOrbMotion({ hidden, docked, size, bottom }: { hidden: boolean; docked: boolean; size: number; bottom: number }) {
  const { width } = useWindowDimensions();
  const x = docked ? (width - size) / 2 : width - size - CORNER_GAP;
  const y = docked ? -TAB_BAR : 0;
  const s = docked ? 1 : CORNER_SCALE;

  useEffect(() => {
    if (!placed) {
      placed = true;
      pos.setValue({ x, y });
      place.setValue(s);
      return;
    }
    Animated.parallel([
      Animated.spring(pos, { toValue: { x, y }, damping: 18, stiffness: 180, mass: 0.9, useNativeDriver: native }),
      Animated.spring(place, { toValue: s, damping: 18, stiffness: 180, mass: 0.9, useNativeDriver: native }),
    ]).start();
  }, [x, y, s]);

  useEffect(() => {
    if (hidden) orbExit();
    else if (!shown) {
      enter(launched ? ENTER_DELAY : 0);
    }
    launched = true;
  }, [hidden]);

  return {
    position: "absolute" as const,
    left: 0,
    bottom,
    width: size,
    height: size,
    zIndex: 41,
    opacity: vis.interpolate({ inputRange: [0, 0.5, 1], outputRange: [0, 1, 1], extrapolate: "clamp" }),
    transform: [
      { translateX: pos.x },
      { translateY: pos.y },
      { scale: Animated.multiply(place, vis.interpolate({ inputRange: [0, 1], outputRange: [0.4, 1] })) },
    ],
  };
}
