/**
 * One Lovelace resource for all 4 Vietnamese Lunar Calendar custom cards.
 * Runs only when a dashboard is loaded, not during HA Core startup.
 * The module dependency graph is awaited by Lovelace before cards render.
 */
import './lich-block-am-duong-viet-nam.js';
import './lich-tuan-am-duong-viet-nam.js';
import './su-kien-am-lich-card.js';
import './lich-block-am-duong-viet-nam-bubble.js';
