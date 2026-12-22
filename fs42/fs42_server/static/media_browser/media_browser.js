(() => {
	'use strict';

	const params = new URLSearchParams(window.location.search);
	const channelNumber = Number.parseInt(params.get('channel'), 10);
	const resolution = params.get('resolution');
	const continueCategory = { id: 'continue-watching', title: 'Continue Watching' };
	const homeDisplayKey = `myflix-hidden-home-categories:${channelNumber}`;
	const autoplayKey = `myflix-autoplay:${channelNumber}`;
	const hiddenHomeCategories = loadHomeDisplay();
	const app = document.getElementById('app');
	if (resolution === '480i') {
		app.classList.add('resolution-480i');
	}
	if (resolution === '1080i') {
		app.classList.add('resolution-1080i');
	}

	const stationTitle = document.getElementById('station-title');
	const channelLabel = document.getElementById('channel-number');
	const railsElement = document.getElementById('rails');
	const hero = document.getElementById('hero');
	const heroArt = document.getElementById('hero-art');
	const heroKicker = document.getElementById('hero-kicker');
	const heroTitle = document.getElementById('hero-title');
	const heroMeta = document.getElementById('hero-meta');
	const heroDescription = document.getElementById('hero-description');
	const heroAction = document.getElementById('hero-action');
	const message = document.getElementById('message');
	const loadingStationName = document.getElementById('loading-station-name');
	const modal = document.getElementById('details-modal');
	if (resolution === '480i') modal.classList.add('resolution-480i');
	if (resolution === '1080i') modal.classList.add('resolution-1080i');
	const detailsClose = document.getElementById('details-close');
	const detailsPoster = document.getElementById('details-poster');
	const detailsType = document.getElementById('details-type');
	const detailsShowName = document.getElementById('details-show-name');
	const detailsTitle = document.getElementById('details-title');
	const detailsMeta = document.getElementById('details-meta');
	const detailsDescription = document.getElementById('details-description');
	const detailsPlay = document.getElementById('details-play');
	const detailsStartOver = document.getElementById('details-start-over');
	const detailsHelp = document.getElementById('details-help');
	const detailsEpisodeSidebar = document.getElementById('details-episode-sidebar');
	const detailsSeasonTitle = document.getElementById('details-season-title');
	const detailsSeasonEpisodes = document.getElementById('details-season-episodes');
	const seasonTabs = document.getElementById('season-tabs');
	const episodeList = document.getElementById('episode-list');
	const libraryNavItems = Array.from(document.querySelectorAll('[data-library-filter]'));
	const libraryMenuToggle = document.getElementById('library-menu-toggle');
	const libraryNavigation = document.getElementById('library-navigation');
	const librarySearches = new Map([
		['movies', { input: document.getElementById('movie-search'), toolbar: document.getElementById('movie-toolbar') }],
		['shows', { input: document.getElementById('show-search'), toolbar: document.getElementById('show-toolbar') }],
	]);

	let allRows = [];
	let rows = [];
	let rowIndex = 0;
	let itemIndexes = [];
	let libraryFilter = 'all';
	let catalogRefreshPending = false;
	let catalogRevision = null;
	let catalogPoll = 0;
	let libraryNavActive = false;
	let libraryNavIndex = 0;
	let selecting = false;
	let openShow = null;
	let detailItem = null;
	let seasonIndex = 0;
	let episodeIndex = 0;

	function loadHomeDisplay() {
		try {
			const categories = JSON.parse(localStorage.getItem(homeDisplayKey));
			return new Set(Array.isArray(categories) ? categories : []);
		} catch (error) {
			console.warn('Could not load Home display settings:', error);
			return new Set();
		}
	}

	function homeCategoryVisible(id) {
		return !hiddenHomeCategories.has(id);
	}

	function movieGenreId(genre) {
		return `genre-${genre.toLocaleLowerCase().replace(/[^a-z0-9]+/g, '-')}`;
	}

	function escapeHtml(value) {
		return String(value ?? '')
			.replaceAll('&', '&amp;')
			.replaceAll('<', '&lt;')
			.replaceAll('>', '&gt;')
			.replaceAll('"', '&quot;')
			.replaceAll("'", '&#039;');
	}

	function metadataParts(item) {
		const parts = [];
		if (item.type === 'episode') {
			if (item.show_title) parts.push(escapeHtml(item.show_title));
			parts.push(`Season ${escapeHtml(item.season ?? 0)} · Episode ${escapeHtml(item.episode ?? 0)}`);
		}
		if (item.year || item.info) parts.push(escapeHtml(item.year || item.info));
		if (item.content_rating) parts.push(`<span class="rating">${escapeHtml(item.content_rating)}</span>`);
		const tmdbRating = Number(item.tmdb_rating);
		if (Number.isFinite(tmdbRating) && tmdbRating > 0) parts.push(`TMDB ★ ${tmdbRating.toFixed(1)}`);
		if (item.type === 'show') {
			const count = (item.seasons || []).reduce((sum, season) => sum + season.episodes.length, 0);
			parts.push(`${item.seasons?.length || 0} season${item.seasons?.length === 1 ? '' : 's'}`);
			parts.push(`${count} episode${count === 1 ? '' : 's'}`);
		}
		if (item.genres?.length) parts.push(item.genres.slice(0, 3).map(escapeHtml).join(' · '));
		return parts;
	}

	function currentItem() {
		return rows[rowIndex]?.items[itemIndexes[rowIndex] || 0] || null;
	}

	function setImage(element, url, alt = '') {
		if (url) {
			element.src = url;
			element.alt = alt;
		} else {
			element.removeAttribute('src');
			element.alt = '';
		}
	}

	function updateHero() {
		const row = rows[rowIndex];
		const item = currentItem();
		if (!row || !item) return;
		if (item.continueMedia) {
			heroKicker.textContent = 'Continue Watching';
			heroTitle.textContent = item.title;
			heroMeta.textContent = continueMediaLabel(item);
			heroDescription.textContent = item.continueMedia.description || item.description || '';
			heroAction.textContent = item.show ? 'View episode' : 'View movie';
			setImage(heroArt, item.image_url);
			return;
		}
		heroKicker.textContent = item.type === 'show' ? 'Series' : 'Film';
		heroTitle.textContent = item.title;
		heroMeta.innerHTML = metadataParts(item).join('<span>•</span>');
		heroDescription.textContent = item.description || `Browse ${row.title}`;
		heroAction.textContent = item.type === 'show' ? '▶ Browse episodes' : 'View details';
		setImage(heroArt, item.image_url, '');
	}

	function renderCard(item, targetRow, targetItem) {
		const cardDisplayTitle = item.tmdb_title || item.title;
		const card = document.createElement('article');
		card.className = 'media-card';
		card.tabIndex = -1;
		card.dataset.row = targetRow;
		card.dataset.item = targetItem;
		card.setAttribute('role', 'option');
		card.setAttribute('aria-label', item.continueMedia
			? `${cardDisplayTitle} · ${continueMediaLabel(item)}`
			: cardDisplayTitle);
		if (item.image_url) {
			const image = document.createElement('img');
			image.src = item.image_url;
			image.alt = '';
			image.loading = 'lazy';
			image.addEventListener('error', () => image.remove());
			card.appendChild(image);
		} else {
			const fallback = document.createElement('div');
			fallback.className = 'fallback';
			fallback.textContent = cardDisplayTitle;
			card.appendChild(fallback);
		}
		const label = document.createElement('div');
		label.className = 'card-label';
		const cardTitle = document.createElement('span');
		cardTitle.className = 'card-title';
		cardTitle.textContent = cardDisplayTitle;
		label.appendChild(cardTitle);
		if (item.continueMedia) {
			const subtitle = document.createElement('span');
			subtitle.className = 'card-title card-episode';
			subtitle.textContent = continueMediaLabel(item);
			label.appendChild(subtitle);
			if (item.continuePosition > 0) {
				const progress = document.createElement('progress');
				progress.className = 'episode-progress';
				progress.max = 1;
				progress.hidden = true;
				progress.setAttribute('aria-label', 'Episode progress');
				label.appendChild(progress);
				updateEpisodeProgress(progress, item.continueMedia);
			}
		}
		const tmdbRating = Number(item.tmdb_rating);
		if (Number.isFinite(tmdbRating) && tmdbRating > 0) {
			const rating = document.createElement('span');
			rating.className = 'card-tmdb';
			rating.textContent = `TMDB ★ ${tmdbRating.toFixed(1)}`;
			label.appendChild(rating);
		}
		card.appendChild(label);
		card.addEventListener('click', () => {
			rowIndex = Number(card.dataset.row);
			itemIndexes[rowIndex] = Number(card.dataset.item);
			renderSelection();
			activateSelection();
		});
		return card;
	}

	function renderSkeletonRails() {
		railsElement.replaceChildren();
		railsElement.classList.add('skeleton-rails');
		for (let row = 0; row < 3; row += 1) {
			const rail = document.createElement('section');
			rail.className = 'rail skeleton-rail';
			rail.setAttribute('aria-hidden', 'true');
			const title = document.createElement('div');
			title.className = 'skeleton-line';
			const strip = document.createElement('div');
			strip.className = 'card-strip';
			for (let card = 0; card < 7; card += 1) {
				const placeholder = document.createElement('div');
				placeholder.className = 'skeleton-card';
				strip.appendChild(placeholder);
			}
			rail.append(title, strip);
			railsElement.appendChild(rail);
		}
	}

	function renderRow(row, targetRow) {
		const rail = document.createElement('section');
		rail.className = 'rail';
		rail.dataset.row = targetRow;
		const title = document.createElement('h2');
		title.textContent = row.title;
		const strip = document.createElement('div');
		strip.className = 'card-strip';
		strip.setAttribute('role', 'listbox');
		row.items.forEach((item, targetItem) => strip.appendChild(renderCard(item, targetRow, targetItem)));
		rail.append(title, strip);
		return rail;
	}

	function renderRows() {
		railsElement.replaceChildren(...rows.map(renderRow));
		railsElement.classList.remove('skeleton-rails');
	}

	function renderLibraryNavigation() {
		libraryNavItems.forEach((item, index) => {
			const selected = item.dataset.libraryFilter === libraryFilter;
			item.classList.toggle('active', selected);
			item.classList.toggle('focused', libraryNavActive && index === libraryNavIndex);
			item.setAttribute('aria-pressed', String(selected));
		});
	}

	function addMovieGenreRows(sourceRows) {
		const genreMap = new Map();
		sourceRows
			.filter((row) => row.kind === 'movies')
			.forEach((row) => {
				row.items.forEach((item) => {
					(item.genres || []).forEach((rawGenre) => {
						String(rawGenre)
							.split(',')
							.map((genre) => genre.trim())
							.filter(Boolean)
							.forEach((genre) => {
								const key = genre.toLocaleLowerCase();
								if (!genreMap.has(key)) genreMap.set(key, { title: genre, items: new Set() });
								genreMap.get(key).items.add(item);
							});
					});
				});
			});
		const genreRows = Array.from(genreMap.entries())
			.map(([key, genre]) => ({
				id: movieGenreId(key),
				kind: 'movies',
				genreRail: true,
				title: genre.title,
				items: Array.from(genre.items).sort((left, right) => left.title.localeCompare(right.title)),
			}))
			.sort((left, right) => left.title.localeCompare(right.title));
		if (!genreRows.length) return sourceRows;
		let insertAt = sourceRows.length;
		for (let index = sourceRows.length - 1; index >= 0; index -= 1) {
			if (sourceRows[index].kind === 'movies') {
				insertAt = index + 1;
				break;
			}
		}
		return [...sourceRows.slice(0, insertAt), ...genreRows, ...sourceRows.slice(insertAt)];
	}

	function selectLibrary(filter, preserveSelection = false) {
		const previousRow = preserveSelection ? rows[rowIndex]?.id : null;
		const previousItem = preserveSelection ? currentItem() : null;
		const scrollTop = preserveSelection ? railsElement.scrollTop : 0;
		libraryFilter = filter;
		const search = librarySearches.get(filter);
		const query = search?.input.value.trim().toLocaleLowerCase();
		app.classList.toggle('library-grid-view', filter !== 'all');
		app.classList.toggle('movie-grid-view', filter === 'movies');
		app.classList.toggle('search-grid-view', Boolean(search));
		for (const [kind, controls] of librarySearches) controls.toolbar.hidden = kind !== filter;
		librarySettings.hidden = filter !== 'settings';
		railsElement.hidden = filter === 'settings';
		if (filter === 'settings') {
			renderLibraryNavigation();
			openSettingsMenu();
			return;
		}
		rows = allRows
			.filter((row) => filter === 'all' ? homeCategoryVisible(row.id) : (row.kind === filter && !row.genreRail))
			.map((row) => {
				if (!query) return row;
				return {
					...row,
					items: row.items.filter((item) =>
						`${item.title} ${item.tmdb_title || ''}`.toLocaleLowerCase().includes(query),
					),
				};
			})
			.filter((row) => row.items.length);
		if (filter === 'all' && homeCategoryVisible(continueCategory.id)) {
			const continueRow = continueWatchingRow();
			if (continueRow.items.length) rows.unshift(continueRow);
		}
		rowIndex = Math.max(0, rows.findIndex((row) => row.id === previousRow));
		itemIndexes = rows.map(() => 0);
		if (previousItem && rows[rowIndex]?.id === previousRow) {
			itemIndexes[rowIndex] = Math.max(0, rows[rowIndex].items.findIndex((item) =>
				item.library_id === previousItem.library_id
				&& (item.video_path || item.title) === (previousItem.video_path || previousItem.title)));
		}
		renderLibraryNavigation();
		renderRows();
		message.hidden = true;
		if (rows.length) {
			renderSelection(!preserveSelection);
		} else renderEmptyLibrary(filter);
		if (preserveSelection) railsElement.scrollTop = scrollTop;
	}

	function renderEmptyLibrary(filter) {
		const empty = document.createElement('div');
		empty.className = 'grid-empty';
		empty.textContent = {
			movies: 'No movies found.',
			shows: 'No TV shows found.',
			all: 'No titles to display on Home. Choose categories in Settings → Display.',
		}[filter];
		railsElement.appendChild(empty);
		heroKicker.textContent = 'Library';
		heroTitle.textContent = filter === 'all' ? 'Home' : empty.textContent;
		heroMeta.replaceChildren();
		heroDescription.textContent = '';
		heroAction.hidden = true;
		setImage(heroArt, '');
	}

	function moveLibraryNavigation(step) {
		libraryNavIndex = (libraryNavIndex + step + libraryNavItems.length) % libraryNavItems.length;
		renderLibraryNavigation();
	}

	function activateLibraryNavigation() {
		const item = libraryNavItems[libraryNavIndex];
		if (!item) return;
		libraryNavActive = false;
		selectLibrary(item.dataset.libraryFilter);
	}

	function setLibraryMenuOpen(open, restoreFocus = false) {
		libraryMenuToggle.setAttribute('aria-expanded', String(open));
		if (restoreFocus) libraryMenuToggle.focus({ preventScroll: true });
	}

	libraryMenuToggle.addEventListener('click', () => {
		setLibraryMenuOpen(libraryMenuToggle.getAttribute('aria-expanded') !== 'true');
	});
	document.addEventListener('pointerdown', (event) => {
		if (!libraryMenuToggle.contains(event.target) && !libraryNavigation.contains(event.target)) {
			setLibraryMenuOpen(false);
		}
	});
	window.addEventListener('resize', () => {
		if (!libraryMenuToggle.getClientRects().length) setLibraryMenuOpen(false);
	});

	libraryNavItems.forEach((item, index) => {
		item.addEventListener('click', () => {
			const menuWasOpen = libraryMenuToggle.getAttribute('aria-expanded') === 'true';
			libraryNavIndex = index;
			libraryNavActive = false;
			selectLibrary(item.dataset.libraryFilter);
			setLibraryMenuOpen(false, menuWasOpen && item.dataset.libraryFilter !== 'settings');
		});
	});

	for (const [filter, { input }] of librarySearches) {
		input.addEventListener('input', () => selectLibrary(filter));
	}

	function typeIntoLibrarySearch(input, key) {
		const value = input.value;
		const start = input.selectionStart ?? value.length;
		const end = input.selectionEnd ?? start;
		let nextValue = value;
		let nextPosition = start;
		if (key === 'Backspace') {
			if (start !== end) nextValue = value.slice(0, start) + value.slice(end);
			else if (start > 0) {
				nextValue = value.slice(0, start - 1) + value.slice(end);
				nextPosition = start - 1;
			}
		} else if (key === 'Delete') {
			nextValue = value.slice(0, start) + value.slice(start === end ? end + 1 : end);
		} else {
			nextValue = value.slice(0, start) + key + value.slice(end);
			nextPosition = start + key.length;
		}
		input.focus({ preventScroll: true });
		input.value = nextValue;
		input.setSelectionRange(nextPosition, nextPosition);
		input.dispatchEvent(new Event('input', { bubbles: true }));
	}

	function renderSelection(scroll = true) {
		const focusSelected = scroll && document.activeElement?.classList.contains('media-card');
		if (scroll) libraryNavActive = false;
		renderLibraryNavigation();
		heroAction.hidden = false;
		document.querySelectorAll('.media-card').forEach((card) => {
			const selected = Number(card.dataset.row) === rowIndex && Number(card.dataset.item) === (itemIndexes[rowIndex] || 0);
			card.classList.toggle('selected', selected);
			card.setAttribute('aria-selected', String(selected));
			if (selected && scroll) {
				if (focusSelected) card.focus({ preventScroll: true });
				card.scrollIntoView({ block: 'nearest', inline: 'nearest' });
			}
		});
		if (libraryFilter === 'all' && scroll)
			document.querySelector(`.rail[data-row="${rowIndex}"]`)?.scrollIntoView({ block: 'nearest' });
		updateHero();
	}

	function moveRow(step) {
		if (!rows.length) return;
		rowIndex = (rowIndex + step + rows.length) % rows.length;
		renderSelection();
	}

	function moveItem(step) {
		const row = rows[rowIndex];
		if (!row?.items.length) return;
		itemIndexes[rowIndex] = ((itemIndexes[rowIndex] || 0) + step + row.items.length) % row.items.length;
		renderSelection();
	}

	function moveGridSelection(step) {
		const selected = document.querySelector('.media-card.selected');
		if (!selected) return false;
		const selectedRect = selected.getBoundingClientRect();
		const selectedX = selectedRect.left + selectedRect.width / 2;
		const selectedY = selectedRect.top + selectedRect.height / 2;
		const candidates = Array.from(document.querySelectorAll('.media-card'))
			.map((card) => {
				const rect = card.getBoundingClientRect();
				return {
					card,
					x: rect.left + rect.width / 2,
					y: rect.top + rect.height / 2,
				};
			})
			.filter((entry) => step < 0 ? entry.y < selectedY - 1 : entry.y > selectedY + 1)
			.sort((left, right) => {
				const leftScore = Math.abs(left.y - selectedY) * 10 + Math.abs(left.x - selectedX);
				const rightScore = Math.abs(right.y - selectedY) * 10 + Math.abs(right.x - selectedX);
				return leftScore - rightScore;
			});
		if (!candidates.length) return false;
		const target = candidates[0].card;
		rowIndex = Number(target.dataset.row);
		itemIndexes[rowIndex] = Number(target.dataset.item);
		renderSelection();
		return true;
	}

	const detailsResume = document.getElementById('details-resume');
	const librarySettings = document.getElementById('library-settings');
	const settingsMenu = document.getElementById('settings-menu');
	const refreshCatalogButton = document.getElementById('settings-refresh-catalog');
	const clearCatalogButton = document.getElementById('settings-clear-cache');
	const clearCatalogLabel = document.getElementById('clear-cache-label');
	const catalogStatus = document.getElementById('catalog-status');
	const catalogProgress = document.getElementById('catalog-progress');
	const catalogPollingKey = `myflix-catalog-polling:${channelNumber}`;
	const catalogPolling = { threads: 4, pause: 0 };
	const catalogPollFields = new Map([
		[document.getElementById('catalog-threads'), { key: 'threads', increment: 1 }],
		[document.getElementById('catalog-pause'), { key: 'pause', increment: 100 }],
	]);
	loadCatalogPollingSettings();
	let catalogActionInFlight = false;
	let confirmCatalogClear = false;
	const progressPanel = document.getElementById('settings-progress');
	const progressTitle = document.getElementById('settings-progress-title');
	const showProgressButton = document.getElementById('settings-show-progress');
	const movieProgressButton = document.getElementById('settings-movie-progress');
	const displayButton = document.getElementById('settings-display');
	const autoplaySwitch = document.getElementById('settings-autoplay');
	const browserPlaybackSwitch = document.getElementById('settings-browser-playback');
	const browserPlaybackKey = `myflix-browser-playback:${channelNumber}`;
	const browserPlayer = document.getElementById('browser-player');
	const browserVideo = document.getElementById('browser-video');
	const browserTitle = document.getElementById('browser-video-title');
	const browserStop = document.getElementById('browser-stop');
	const browserFullscreen = document.getElementById('browser-fullscreen');
	const ios = /iPhone|iPad|iPod/i.test(navigator.userAgent)
		|| (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1);
	const browserStatus = document.getElementById('browser-video-status');
	let browserPlaybackEnabled = false;
	let browserSession = null;
	let browserProgressWrites = Promise.resolve();
	const settingsMenuControls = Array.from(settingsMenu.querySelectorAll('button, input'));
	const countdown = document.getElementById('autoplay-countdown');
	const countdownTime = document.getElementById('autoplay-time');
	const countdownEpisode = document.getElementById('autoplay-episode');
	const countdownCancel = document.getElementById('autoplay-cancel');
	const countdownError = document.getElementById('autoplay-error');
	let autoplayEnabled = true;
	let focusBeforeCountdown = null;
	try {
		autoplayEnabled = localStorage.getItem(autoplayKey) !== 'off';
		browserPlaybackEnabled = localStorage.getItem(browserPlaybackKey) === 'on';
	} catch (error) {
		console.warn('Could not load the autoplay preference:', error);
	}
	autoplaySwitch.setAttribute('aria-checked', String(autoplayEnabled));
	browserPlaybackSwitch.setAttribute('aria-checked', String(browserPlaybackEnabled));
	const displayPanel = document.getElementById('display-settings');
	const displayBack = document.getElementById('display-back');
	const displayCategories = document.getElementById('display-categories');
	const displayStatus = document.getElementById('display-status');
	let selectedSettingsButton = settingsMenuControls[0];
	let settingsFocusedControl = null;

	function markSettingsFocus(control) {
		settingsFocusedControl?.classList.remove('remote-focused');
		settingsFocusedControl = control;
		control.classList.add('remote-focused');
	}

	function focusSettingsControl(control) {
		markSettingsFocus(control);
		control.focus();
	}

	librarySettings.addEventListener('focusin', (event) => {
		if (event.target.matches('button, input')) markSettingsFocus(event.target);
	});
	const settingsBack = document.getElementById('settings-back');

	function catalogPollingValue(input, value, fallback) {
		const number = typeof value === 'number' ? value : Number.NaN;
		return Number.isFinite(number)
			? Math.max(Number(input.min), Math.min(Number(input.max), Math.trunc(number)))
			: fallback;
	}

	function loadCatalogPollingSettings() {
		let saved;
		try {
			saved = JSON.parse(localStorage.getItem(catalogPollingKey));
		} catch (error) {
			console.warn('Could not load catalog polling settings:', error);
		}
		for (const [input, { key }] of catalogPollFields) {
			catalogPolling[key] = catalogPollingValue(input, saved?.[key], catalogPolling[key]);
			input.value = catalogPolling[key];
			input.addEventListener('change', () => saveCatalogPollingField(input, input.valueAsNumber));
		}
	}

	function saveCatalogPollingField(input, value) {
		const { key } = catalogPollFields.get(input);
		catalogPolling[key] = catalogPollingValue(input, value, catalogPolling[key]);
		input.value = catalogPolling[key];
		try {
			localStorage.setItem(catalogPollingKey, JSON.stringify(catalogPolling));
		} catch (error) {
			console.warn('Could not save catalog polling settings:', error);
		}
	}
	const settingsList = document.getElementById('settings-progress-list');
	const settingsActions = librarySettings.querySelector('.settings-actions');
	const settingsRestart = document.getElementById('settings-restart');
	const resetProgressButton = document.getElementById('settings-reset-progress');
	const clearHistoryButton = document.getElementById('settings-clear-history');
	const settingsActionButtons = [settingsRestart, resetProgressButton, clearHistoryButton];
	const historyStatus = document.getElementById('history-status');
	let settingsItems = [];
	let settingsKind = 'shows';
	let settingsIndex = 0;
	let watchHistory = new Map();
	let historyRequest = 0;
	let resumeEpisode = null;
	let confirmHistoryAction = '';
	let clearingHistory = false;

	function showEpisodes(show) {
		return show.seasons.flatMap((season) => season.episodes);
	}

	function playbackViewKey() {
		return `myflix-playback-view:${channelNumber}`;
	}

	function clearPlaybackView() {
		try {
			localStorage.removeItem(playbackViewKey());
		} catch (error) {
			console.warn('Could not clear the saved playback view:', error);
		}
	}

	function rememberPlaybackView() {
		const homeItem = libraryFilter === 'all' && !openShow ? currentItem() : null;
		const episode = openShow?.seasons[seasonIndex]?.episodes[episodeIndex] || (homeItem?.show && homeItem.continueMedia);
		const movie = detailItem?.movie_path ? detailItem : null;
		if (!episode && !movie) return;
		try {
			localStorage.setItem(playbackViewKey(), JSON.stringify({
				episodePath: episode?.history_path,
				moviePath: movie?.history_path,
				homeShowPath: homeItem?.show ? showEpisodes(homeItem.show)[0]?.history_path : undefined,
				detailsOpen: Boolean(detailItem),
				filter: libraryFilter,
				railsTop: railsElement.scrollTop,
				seasonsLeft: seasonTabs.scrollLeft,
				episodesTop: episodeList.scrollTop,
				sidebarTop: detailsSeasonEpisodes.scrollTop,
			}));
		} catch (error) {
			console.warn('Could not save the playback view:', error);
		}
	}

	async function restoreSavedPlaybackView() {
		let view;
		try {
			view = JSON.parse(localStorage.getItem(playbackViewKey()));
		} catch (error) {
			console.warn('Could not read the saved playback view:', error);
		}
		if (!view?.episodePath && !view?.moviePath) return;
		clearPlaybackView();
		if (view.moviePath) {
			const movie = allRows.filter((row) => row.kind === 'movies' && !row.genreRail)
				.flatMap((row) => row.items).find((item) => item.history_path === view.moviePath);
			if (movie) {
				selectLibrary(view.filter === 'movies' ? 'movies' : 'all');
				openItemDetails(movie);
				railsElement.scrollTo({ top: view.railsTop, behavior: 'instant' });
			}
			return;
		}
		if (view.homeShowPath) {
			const index = rows[0]?.kind === 'continue'
				? rows[0].items.findIndex((item) => item.show && showEpisodes(item.show)[0]?.history_path === view.homeShowPath)
				: -1;
			if (index !== -1) {
				rowIndex = 0;
				itemIndexes[0] = index;
				renderSelection();
			}
			return;
		}
		for (const row of allRows.filter((entry) => entry.kind === 'shows')) {
			for (const show of row.items) {
				const savedSeason = show.seasons.findIndex((season) =>
					season.episodes.some((episode) => episode.history_path === view.episodePath));
				if (savedSeason < 0) continue;
				const episodes = show.seasons[savedSeason].episodes;
				const savedEpisode = episodes.findIndex((episode) => episode.history_path === view.episodePath);
				selectLibrary(view.filter === 'shows' ? 'shows' : 'all');
				await openShowDetails(show);
				if (openShow !== show) return;
				seasonIndex = savedSeason;
				episodeIndex = savedEpisode;
				renderShowDetails();
				if (view.detailsOpen) openItemDetails(episodes[savedEpisode]);
				requestAnimationFrame(() => {
					railsElement.scrollTo({ top: view.railsTop, behavior: 'instant' });
					seasonTabs.scrollTo({ left: view.seasonsLeft, behavior: 'instant' });
					episodeList.scrollTo({ top: view.episodesTop, behavior: 'instant' });
					detailsSeasonEpisodes.scrollTo({ top: view.sidebarTop, behavior: 'instant' });
				});
				return;
			}
		}
	}

	function resetHistoryConfirmation() {
		if (confirmHistoryAction) historyStatus.hidden = true;
		confirmHistoryAction = '';
		clearHistoryButton.textContent = 'Clear Watch History';
		resetProgressButton.textContent = 'Reset Progress';
	}

	async function refreshWatchHistory() {
		const request = ++historyRequest;
		const history = await window.fs42Api.get(`media-browser/${channelNumber}/episode-history`, { cache: 'no-store' });
		if (request !== historyRequest || clearingHistory) return false;
		watchHistory = new Map(history.map((entry) => [entry.path, entry]));
		updateContinueWatchingRow();
		return true;
	}

	function selectSettingsItem(index, focus = true) {
		if (!settingsItems.length) return;
		settingsIndex = Math.max(0, Math.min(index, settingsItems.length - 1));
		for (const [position, button] of Array.from(settingsList.children).entries()) {
			button.setAttribute('aria-pressed', String(position === settingsIndex));
		}
		const entries = settingsHistoryEntries(settingsItems[settingsIndex], settingsKind);
		const canReset = entries.some((entry) => isInProgress(watchHistory.get(entry.history_path)));
		const canClear = entries.some((entry) => watchHistory.get(entry.history_path)?.watched);
		if ((!canReset && document.activeElement === resetProgressButton)
			|| (!canClear && document.activeElement === clearHistoryButton)) settingsRestart.focus();
		resetProgressButton.hidden = !canReset;
		clearHistoryButton.hidden = !canClear;
		if (focus) focusSettingsControl(settingsList.children[settingsIndex]);
	}

	function renderSettingsItems() {
		settingsList.replaceChildren();
		settingsActions.hidden = !settingsItems.length;
		if (!settingsItems.length) {
			settingsList.textContent = settingsKind === 'movies'
				? 'No watched or in-progress movies yet.' : 'No watched or in-progress TV shows yet.';
			return;
		}
		settingsItems.forEach((_, index) => {
			const button = document.createElement('button');
			button.type = 'button';
			button.className = 'settings-show';
			button.addEventListener('focus', () => selectSettingsItem(index, false));
			button.addEventListener('click', () => {
				selectSettingsItem(index, false);
				settingsRestart.focus();
			});
			settingsList.appendChild(button);
		});
		updateSettingsHistoryLabels();
	}

	function updateSettingsHistoryLabels() {
		if (progressPanel.hidden) return;
		for (const [index, button] of Array.from(settingsList.children).entries()) {
			const item = settingsItems[index];
			const state = settingsKind === 'movies' ? movieHistoryLabel(item) : showHistoryLabel(item);
			button.textContent = `${item.title} · ${state}`;
		}
		selectSettingsItem(settingsIndex, false);
	}

	function isInProgress(history) {
		return !history?.finished && history?.position_seconds > 0;
	}

	function settingsHistoryEntries(item, kind) {
		return kind === 'movies' ? [item] : showEpisodes(item);
	}

	function trackedSettingsItems(kind) {
		return allRows.filter((row) => row.kind === kind && !row.genreRail)
			.flatMap((row) => row.items)
			.filter((item) => settingsHistoryEntries(item, kind).some((entry) => {
				const history = watchHistory.get(entry.history_path);
				return history?.watched || isInProgress(history);
			}))
			.sort((left, right) => left.title.localeCompare(right.title));
	}

	function refreshSettingsItems(focusList = false) {
		if (progressPanel.hidden) return;
		const selected = settingsItems[settingsIndex];
		const updated = trackedSettingsItems(settingsKind);
		if (!focusList && updated.length === settingsItems.length
			&& updated.every((item, index) => item === settingsItems[index])) {
			updateSettingsHistoryLabels();
			return;
		}
		const action = document.activeElement;
		const moveFocus = focusList || settingsList.contains(action)
			|| (settingsActions.contains(action) && !updated.includes(selected));
		settingsItems = updated;
		const index = updated.indexOf(selected);
		settingsIndex = index >= 0 ? index : Math.max(0, Math.min(settingsIndex, updated.length - 1));
		if (index < 0) resetHistoryConfirmation();
		renderSettingsItems();
		if (moveFocus) {
			if (settingsItems.length) selectSettingsItem(settingsIndex);
			else settingsBack.focus();
		}
	}

	function showHistoryLabel(show) {
		const episodes = showEpisodes(show);
		const watched = episodes.filter((episode) => watchHistory.get(episode.history_path)?.watched).length;
		const inProgress = episodes.filter((episode) => isInProgress(watchHistory.get(episode.history_path))).length;
		return `${watched} of ${episodes.length} watched${inProgress ? ` · ${inProgress} in progress` : ''}`;
	}

	function movieHistoryLabel(movie) {
		const history = watchHistory.get(movie.history_path);
		return isInProgress(history) ? `In progress · ${episodePositionLabel(history.position_seconds)}` : 'Watched';
	}

	function openSettingsMenu() {
		progressPanel.hidden = true;
		displayPanel.hidden = true;
		settingsMenu.hidden = false;
		focusSettingsControl(selectedSettingsButton);
	}

	function renderDisplayCategories() {
		const focusedId = displayCategories.contains(document.activeElement)
			? document.activeElement.dataset.categoryId : null;
		const scrollTop = displayCategories.scrollTop;
		const categories = [continueCategory, ...allRows];
		displayCategories.replaceChildren();
		for (const category of categories) {
			const button = document.createElement('button');
			button.className = 'settings-show settings-category';
			button.type = 'button';
			button.dataset.categoryId = category.id;
			button.setAttribute('role', 'switch');
			const label = document.createElement('span');
			label.textContent = category.title;
			const state = document.createElement('span');
			state.className = 'category-switch';
			state.setAttribute('aria-hidden', 'true');
			button.append(label, state);
			const updateState = () => {
				const visible = homeCategoryVisible(category.id);
				button.setAttribute('aria-checked', String(visible));
			};
			updateState();
			button.addEventListener('click', () => {
				if (homeCategoryVisible(category.id)) hiddenHomeCategories.add(category.id);
				else hiddenHomeCategories.delete(category.id);
				updateState();
				try {
					localStorage.setItem(homeDisplayKey, JSON.stringify([...hiddenHomeCategories]));
					displayStatus.hidden = true;
				} catch (error) {
					displayStatus.textContent = 'These choices could not be saved on this device.';
					displayStatus.hidden = false;
				}
			});
			displayCategories.appendChild(button);
			if (category.id === focusedId) button.focus({ preventScroll: true });
		}
		displayCategories.scrollTop = scrollTop;
	}

	function openDisplaySettings() {
		selectedSettingsButton = displayButton;
		settingsMenu.hidden = true;
		progressPanel.hidden = true;
		displayPanel.hidden = false;
		displayStatus.hidden = true;
		renderDisplayCategories();
		focusSettingsControl(displayCategories.firstElementChild);
	}

	async function openProgressSettings(kind) {
		settingsKind = kind;
		selectedSettingsButton = kind === 'movies' ? movieProgressButton : showProgressButton;
		settingsMenu.hidden = true;
		displayPanel.hidden = true;
		progressPanel.hidden = false;
		progressTitle.textContent = kind === 'movies' ? 'Movie Progress' : 'TV Show Progress';
		settingsRestart.textContent = kind === 'movies' ? 'Restart Movie' : 'Restart Show';
		settingsItems = [];
		settingsIndex = 0;
		historyStatus.hidden = true;
		refreshSettingsItems(true);
		try {
			if (!(await refreshWatchHistory()) || libraryFilter !== 'settings' || progressPanel.hidden || settingsKind !== kind) return;
			refreshSettingsItems();
		} catch (error) {
			if (libraryFilter === 'settings' && !progressPanel.hidden && settingsKind === kind) {
				historyStatus.textContent = `Could not load watch history: ${error.detail || error.message}`;
				historyStatus.hidden = false;
			}
		}
	}

	async function changeSettingsHistory(action) {
		const item = settingsItems[settingsIndex];
		if (!item || clearingHistory) return;
		const kind = settingsKind;
		const isMovie = kind === 'movies';
		const reset = action === 'reset';
		const entries = settingsHistoryEntries(item, kind);
		if (confirmHistoryAction !== action) {
			resetHistoryConfirmation();
			confirmHistoryAction = action;
			const button = reset ? resetProgressButton : clearHistoryButton;
			button.textContent = reset ? 'Confirm Reset Progress' : 'Confirm Clear History';
			historyStatus.textContent = reset
				? `Resets saved playback time for ${item.title} and keeps Watched marks. Press OK to confirm.`
				: `Removes saved playback time and Watched marks for ${item.title}. Press OK to confirm.`;
			historyStatus.hidden = false;
			return;
		}
		clearingHistory = true;
		resetHistoryConfirmation();
		try {
			const endpoint = isMovie ? 'clear-movie-history' : 'clear-episode-history';
			const paths = isMovie ? { movie_path: item.movie_path } : { episode_paths: entries.map((episode) => episode.episode_path) };
			const query = reset ? '?progress_only=true' : '';
			await window.fs42Api.post(`media-browser/${channelNumber}/${endpoint}${query}`, { library_id: item.library_id, ...paths });
			++historyRequest;
			for (const entry of entries) {
				const history = watchHistory.get(entry.history_path);
				if (!reset || (history && !history.finished && !history.watched)) {
					watchHistory.delete(entry.history_path);
				} else if (history && !history.finished) {
					watchHistory.set(entry.history_path, { ...history, finished: true, position_seconds: 0 });
				}
			}
			if (libraryFilter === 'settings' && !progressPanel.hidden && settingsKind === kind) {
				refreshSettingsItems();
				historyStatus.textContent = reset ? `Progress reset for ${item.title}.` : `Watch history cleared for ${item.title}.`;
				historyStatus.hidden = false;
			}
		} catch (error) {
			if (libraryFilter === 'settings' && !progressPanel.hidden && settingsKind === kind) {
				historyStatus.textContent = `Could not ${reset ? 'reset progress' : 'clear watch history'}: ${error.detail || error.message}`;
				historyStatus.hidden = false;
			}
		} finally {
			clearingHistory = false;
		}
	}

	function resumeFor(show) {
		const episodes = showEpisodes(show);
		const positions = new Map(episodes.map((episode, index) => [episode.history_path, index]));
		for (const [path, progress] of watchHistory) {
			const index = positions.get(path);
			if (index === undefined) continue;
			return episodeForResume(episodes, index, progress);
		}
		return null;
	}

	function episodeForResume(episodes, index, progress) {
		return progress.finished
			? episodes.slice(index + 1).find((episode) => !watchHistory.get(episode.history_path)?.watched)
			: episodes[index];
	}

	function continueMediaLabel(item) {
		const media = item.continueMedia;
		const label = item.show ? `S${media.season} E${media.episode}` : 'Continue';
		return item.continuePosition > 0 ? `${label} · ${episodePositionLabel(item.continuePosition)}` : label;
	}

	function continueWatchingRow() {
		const byEpisodePath = new Map();
		const byMoviePath = new Map();
		for (const row of allRows.filter((entry) => entry.kind === 'movies' && !entry.genreRail)) {
			for (const movie of row.items) {
				if (movie.history_path) byMoviePath.set(movie.history_path, movie);
			}
		}
		for (const row of allRows.filter((entry) => entry.kind === 'shows')) {
			for (const show of row.items) {
				const episodes = showEpisodes(show);
				episodes.forEach((episode, index) => byEpisodePath.set(episode.history_path, { show, episodes, index }));
			}
		}
		const seen = new Set();
		const items = [];
		for (const [path, progress] of watchHistory) {
			const entry = byEpisodePath.get(path);
			const movie = byMoviePath.get(path);
			if (movie && !entry && !progress.finished && progress.position_seconds > 0) {
				items.push({ ...movie, continueMedia: movie, continuePosition: progress.position_seconds });
				continue;
			}
			if (!entry || seen.has(entry.show)) continue;
			const { show, episodes, index } = entry;
			seen.add(show);
			const episode = episodeForResume(episodes, index, progress);
			if (!episode) continue;
			items.push({
				...show,
				show,
				continueMedia: episode,
				continuePosition: progress.finished ? 0 : (progress.position_seconds || 0),
				image_url: show.image_url || episode.image_url,
			});
		}
		return { ...continueCategory, kind: 'continue', items };
	}

	function updateContinueWatchingRow() {
		if (libraryFilter !== 'all' || !allRows.length || !homeCategoryVisible(continueCategory.id)) return;
		const continueRow = continueWatchingRow();
		if (rows[0]?.kind !== 'continue' && !continueRow.items.length) return;
		const selectedRow = rows[rowIndex];
		const selectedItem = currentItem();
		let continueScroll = 0;
		if (rows[0]?.kind === 'continue') {
			const previousRail = railsElement.querySelector('.rail[data-row="0"]');
			continueScroll = previousRail?.querySelector('.card-strip').scrollLeft || 0;
			rows.shift();
			itemIndexes.shift();
			previousRail?.remove();
		}
		if (continueRow.items.length) {
			railsElement.querySelector('.grid-empty')?.remove();
			rows.unshift(continueRow);
			const selectedMedia = selectedItem?.show || selectedItem?.continueMedia;
			const selectedIndex = continueRow.items.findIndex((item) => (item.show || item.continueMedia) === selectedMedia);
			itemIndexes.unshift(Math.max(0, selectedIndex));
			const rail = renderRow(continueRow, 0);
			railsElement.prepend(rail);
			rail.querySelector('.card-strip').scrollLeft = continueScroll;
		}
		railsElement.querySelectorAll('.rail[data-row]').forEach((rail, index) => {
			rail.dataset.row = index;
			rail.querySelectorAll('.media-card').forEach((card) => { card.dataset.row = index; });
		});
		rowIndex = Math.max(0, rows.indexOf(selectedRow));
		if (rows.length) renderSelection(false);
		else renderEmptyLibrary('all');
	}

	function saveBrowserPosition(session, finished = false) {
		const position = browserVideo.currentTime;
		if (!finished && (!session.started || session.finished || !Number.isFinite(position))) return browserProgressWrites;
		session.lastSavedAt = Date.now();
		browserProgressWrites = browserProgressWrites
			.catch(() => {})
			.then(async () => {
				const response = await fetch(`/media-browser/${channelNumber}/video-progress/${session.path}`, {
					method: 'POST',
					headers: { 'Content-Type': 'application/json' },
					body: JSON.stringify({ position_seconds: finished ? 0 : position, finished }),
					keepalive: true,
				});
				if (!response.ok) throw new Error('Could not save playback progress.');
			});
		browserProgressWrites.catch((error) => console.warn(error));
		return browserProgressWrites;
	}

	function exitBrowserFullscreen() {
		try {
			if (browserVideo.webkitDisplayingFullscreen && typeof browserVideo.webkitExitFullscreen === 'function') {
				browserVideo.webkitExitFullscreen();
			} else if (document.fullscreenElement === browserVideo) {
				document.exitFullscreen().catch(console.warn);
			}
		} catch (error) {
			console.warn('Could not exit fullscreen:', error);
		}
	}

	browserFullscreen.hidden = !ios || !(typeof browserVideo.webkitEnterFullscreen === 'function' || document.fullscreenEnabled);
	browserFullscreen.addEventListener('click', async () => {
		if (!browserSession) return;
		try {
			if (typeof browserVideo.webkitEnterFullscreen === 'function' && browserVideo.webkitSupportsFullscreen) {
				browserVideo.webkitEnterFullscreen();
			} else if (document.fullscreenEnabled && browserVideo.requestFullscreen) {
				await browserVideo.requestFullscreen();
			} else {
				throw new Error('Fullscreen is unavailable for this video.');
			}
		} catch (error) {
			browserStatus.textContent = 'Fullscreen is unavailable for this video.';
			browserStatus.hidden = false;
		}
	});

	async function stopBrowserPlayback() {
		const session = browserSession;
		if (!session) return;
		browserSession = null;
		clearInterval(session.countdown);
		const saved = saveBrowserPosition(session);
		exitBrowserFullscreen();
		browserVideo.pause();
		browserVideo.removeAttribute('src');
		browserVideo.load();
		browserPlayer.hidden = true;
		countdown.hidden = true;
		focusBeforeCountdown = null;
		app.inert = false;
		modal.inert = false;
		session.previousFocus?.focus?.({ preventScroll: true });
		try {
			await saved;
		} catch (error) {
			console.warn(error);
		}
		if (!browserSession) await restorePlaybackPage();
	}

	function startBrowserPlayback(item, libraryId, nextEpisodes, resume, previousFocus = document.activeElement) {
		const path = [libraryId, ...(item.episode_path || item.movie_path).split('/')].map(encodeURIComponent).join('/');
		const session = {
			path, libraryId, nextEpisodes, previousFocus, started: false, finished: false, lastSavedAt: Date.now(),
			resumeAt: resume && !watchHistory.get(item.history_path)?.finished
				? watchHistory.get(item.history_path)?.position_seconds || 0 : 0,
		};
		browserSession = session;
		browserTitle.textContent = item.title;
		browserStatus.hidden = true;
		app.inert = true;
		modal.inert = true;
		browserPlayer.hidden = false;
		browserFullscreen.disabled = true;
		browserVideo.focus({ preventScroll: true });
		const stream = ios && /\.(mkv|avi)$/i.test(item.episode_path || item.movie_path)
			? 'ios-video/index.m3u8' : 'video';
		browserVideo.src = `/media-browser/${channelNumber}/${stream}/${path}`;
		browserVideo.play().catch((error) => {
			if (browserSession !== session || error.name === 'AbortError') return;
			if (error.name === 'NotAllowedError') {
				browserStatus.textContent = 'Press Play to start the video.';
				browserStatus.hidden = false;
				browserVideo.focus({ preventScroll: true });
			} else showBrowserVideoError();
		});
	}

	function showBrowserVideoError() {
		if (!browserSession) return;
		browserStatus.textContent = 'This video could not play in the browser. Turn off Browser Playback in Settings to try MPV.';
		browserStatus.hidden = false;
	}

	function seekToBrowserResumePosition() {
		if (!browserSession?.resumeAt || browserVideo.readyState < 1 || !Number.isFinite(browserVideo.duration)) return;
		const position = browserSession.resumeAt;
		browserSession.resumeAt = 0;
		if (position < browserVideo.duration) browserVideo.currentTime = position;
	}
	browserVideo.addEventListener('loadedmetadata', seekToBrowserResumePosition);
	browserVideo.addEventListener('loadedmetadata', () => { browserFullscreen.disabled = false; });
	browserVideo.addEventListener('durationchange', seekToBrowserResumePosition);
	browserVideo.addEventListener('playing', () => {
		if (!browserSession) return;
		browserSession.started = true;
		browserStatus.hidden = true;
	});
	browserVideo.addEventListener('timeupdate', () => {
		if (browserSession && Date.now() - browserSession.lastSavedAt >= 5000) saveBrowserPosition(browserSession);
	});
	browserVideo.addEventListener('pause', () => {
		if (browserSession && !browserVideo.ended) saveBrowserPosition(browserSession);
	});
	browserVideo.addEventListener('error', showBrowserVideoError);
	browserVideo.addEventListener('ended', () => {
		const session = browserSession;
		if (!session || session.finished) return;
		session.finished = true;
		saveBrowserPosition(session, true);
		const [next, ...remaining] = session.nextEpisodes;
		if (!autoplayEnabled || !next) {
			stopBrowserPlayback();
			return;
		}
		exitBrowserFullscreen();
		let seconds = 5;
		showAutoplayCountdown({ detail: { path: next.history_path, seconds } });
		session.countdown = setInterval(() => {
			if (--seconds > 0) {
				showAutoplayCountdown({ detail: { path: next.history_path, seconds } });
				return;
			}
			clearInterval(session.countdown);
			showAutoplayCountdown({ detail: { seconds: 0 } });
			startBrowserPlayback(next, session.libraryId, remaining, false, session.previousFocus);
		}, 1000);
	});
	browserStop.addEventListener('click', stopBrowserPlayback);
	window.addEventListener('myflix-window-hidden', stopBrowserPlayback);
	window.addEventListener('pagehide', () => {
		if (browserSession) saveBrowserPosition(browserSession);
	});

	async function playItem(item, show = openShow, resume = false) {
		if (!item?.video_path || selecting) return;
		const libraryId = item.episode_path ? show?.library_id : item.library_id;
		if (browserPlaybackEnabled && libraryId && (item.movie_path || item.episode_path)) {
			const episodes = item.episode_path && show ? showEpisodes(show) : [];
			const index = episodes.findIndex((episode) => episode.history_path === item.history_path);
			startBrowserPlayback(item, libraryId, index < 0 ? [] : episodes.slice(index + 1), resume);
			return;
		}
		selecting = true;
		message.classList.remove('loading');
		message.textContent = `Starting ${item.title}…`;
		message.classList.remove('error');
		message.hidden = false;
		try {
			if (item.type === 'episode' && show) {
				const episodes = showEpisodes(show);
				rememberPlaybackView();
				await window.fs42Api.post(`media-browser/${channelNumber}/play-episodes`, {
					library_id: show.library_id,
					episode_paths: episodes.slice(episodes.indexOf(item)).map((episode) => episode.episode_path),
					resume,
					autoplay: autoplayEnabled,
				});
				selecting = false;
				message.hidden = true;
			} else if (item.movie_path) {
				rememberPlaybackView();
				await window.fs42Api.post(`media-browser/${channelNumber}/play-movie`, {
					library_id: item.library_id,
					movie_path: item.movie_path,
					resume,
				});
				selecting = false;
				message.hidden = true;
			} else {
				await window.fs42Api.post(`ppv/${channelNumber}/play_file`, { file_path: item.video_path });
			}
		} catch (error) {
			clearPlaybackView();
			message.textContent = `Could not play ${item.title}: ${error.detail || error.message || 'Unknown error'}`;
			message.classList.add('error');
			selecting = false;
		}
	}

	function showAutoplayCountdown({ detail }) {
		if (detail.seconds <= 0) {
			countdown.hidden = true;
			focusBeforeCountdown?.focus({ preventScroll: true });
			focusBeforeCountdown = null;
			return;
		}
		if (countdown.hidden) {
			focusBeforeCountdown = document.activeElement;
			const episode = (openShow ? showEpisodes(openShow) : [])
				.find((item) => item.history_path === detail.path);
			countdownEpisode.textContent = episode?.title || detail.path.split(/[\\/]/).pop().replace(/\.[^.]+$/, '');
			countdownCancel.disabled = false;
			countdownError.hidden = true;
			countdown.hidden = false;
			countdownCancel.focus({ preventScroll: true });
		}
		countdownTime.textContent = `Next episode in ${detail.seconds}`;
	}

	async function cancelAutoplayCountdown() {
		if (countdown.hidden || countdownCancel.disabled) return;
		if (browserSession) {
			await stopBrowserPlayback();
			return;
		}
		countdownCancel.disabled = true;
		try {
			await window.fs42Api.post('player/web/key/Escape', {});
		} catch (error) {
			countdownCancel.disabled = false;
			countdownError.textContent = 'Could not cancel autoplay.';
			countdownError.hidden = false;
		}
	}

	let episodeRuntimeObserver;

	async function loadEpisodeRuntime(episode) {
		if (episode.runtime_seconds > 0) return episode.runtime_seconds;
		if (!episode.runtime_url) return null;
		episode.runtimeRequest ??= fetch(episode.runtime_url)
			.then((response) => response.ok ? response.json() : null)
			.catch(() => null);
		const runtime = await episode.runtimeRequest;
		if (Number.isFinite(runtime?.seconds) && runtime.seconds > 0) {
			episode.runtime_seconds = runtime.seconds;
			return runtime.seconds;
		}
		if (Number.isInteger(runtime?.minutes) && runtime.minutes > 0) return runtime.minutes * 60;
		delete episode.runtimeRequest;
		return null;
	}

	async function showEpisodeRuntime(info, episode) {
		const duration = await loadEpisodeRuntime(episode);
		if (duration) info.append(` • ${Math.max(1, Math.round(duration / 60))} min`);
	}

	function episodePositionLabel(seconds) {
		const whole = Math.floor(seconds);
		const minutes = Math.floor(whole / 60);
		const remainder = String(whole % 60).padStart(2, '0');
		return `${minutes}:${remainder}`;
	}

	function updateResumeAction() {
		resumeEpisode = resumeFor(openShow);
		detailsResume.hidden = !resumeEpisode;
		if (resumeEpisode) {
			const position = watchHistory.get(resumeEpisode.history_path)?.position_seconds || 0;
			const timeLabel = position > 0 ? ` · ${episodePositionLabel(position)}` : '';
			detailsResume.textContent = `▶ Resume S${resumeEpisode.season} E${resumeEpisode.episode}${timeLabel}`;
		}
		detailsHelp.textContent = resumeEpisode
			? '↑ from first episode to Resume · ↓ episodes · OK select · Back close'
			: '← → season · ↑ ↓ episode · OK details · Back close';
	}

	function appendEpisodeIndicators(container, episode) {
		const indicators = document.createElement('span');
		indicators.className = 'episode-indicators';
		indicators.dataset.historyPath = episode.history_path;
		indicators.innerHTML = '<span class="episode-watched" hidden>✓ Watched</span><span class="episode-next" hidden></span><progress class="episode-progress" max="1" aria-label="Episode progress" hidden></progress>';
		container.appendChild(indicators);
	}

	async function updateEpisodeProgress(progressBar, episode) {
		const history = watchHistory.get(episode.history_path);
		if ((history?.position_seconds || 0) <= 0) {
			progressBar.value = history?.watched ? 1 : 0;
			progressBar.hidden = !history?.watched;
			return;
		}
		const duration = await loadEpisodeRuntime(episode);
		if (!progressBar.isConnected || watchHistory.get(episode.history_path) !== history) return;
		progressBar.hidden = !duration;
		if (duration) progressBar.value = Math.min(history.position_seconds / duration, 0.99);
	}

	function updateEpisodeIndicators() {
		const episodes = openShow ? showEpisodes(openShow) : detailItem?.movie_path ? [detailItem] : [];
		const byPath = new Map(episodes.map((episode) => [episode.history_path, episode]));
		const next = openShow && (resumeFor(openShow) || episodes.find((episode) => !watchHistory.get(episode.history_path)?.watched));
		for (const indicators of modal.querySelectorAll('.episode-indicators')) {
			const path = indicators.dataset.historyPath;
			const history = watchHistory.get(path);
			const position = history?.position_seconds || 0;
			indicators.querySelector('.episode-watched').hidden = !history?.watched;
			const nextLabel = indicators.querySelector('.episode-next');
			nextLabel.hidden = path !== next?.history_path;
			nextLabel.textContent = position > 0 ? `Continue · ${episodePositionLabel(position)}` : 'Up next';
			const episode = byPath.get(path);
			if (episode) updateEpisodeProgress(indicators.querySelector('.episode-progress'), episode);
		}
	}

	async function restorePlaybackPage() {
		clearPlaybackView();
		selecting = false;
		message.hidden = true;
		applyPendingCatalog();
		try {
			if (!(await refreshWatchHistory())) return;
			updateEpisodeIndicators();
			if (openShow && !detailItem) updateResumeAction();
			else if (detailItem) updateDetailsPlayLabel();
			if (libraryFilter === 'settings') refreshSettingsItems();
		} catch (error) {
			console.warn('Could not refresh episode history after playback:', error);
		}
	}

	function renderShowDetails() {
		if (!openShow) return;
		detailItem = null;
		modal.classList.remove('item-detail-open', 'episode-detail-open');
		detailsType.textContent = 'SERIES';
		detailsShowName.hidden = true;
		detailsMeta.hidden = false;
		detailsPoster.onerror = null;
		detailsPlay.hidden = true;
		detailsStartOver.hidden = true;
		updateResumeAction();
		detailsEpisodeSidebar.hidden = true;
		seasonTabs.hidden = false;
		episodeList.hidden = false;
		detailsHelp.hidden = false;
		const seasons = openShow.seasons || [];
		seasonIndex = Math.max(0, Math.min(seasonIndex, seasons.length - 1));
		const season = seasons[seasonIndex];
		episodeIndex = Math.max(0, Math.min(episodeIndex, Math.max(0, (season?.episodes.length || 1) - 1)));

		detailsTitle.textContent = openShow.title;
		detailsMeta.innerHTML = metadataParts(openShow).join('<span>•</span>');
		detailsDescription.textContent = openShow.description || '';
		detailsDescription.hidden = !detailsDescription.textContent.trim();
		setImage(detailsPoster, openShow.image_url, `${openShow.title} poster`);
		seasonTabs.replaceChildren();
		seasons.forEach((entry, index) => {
			const button = document.createElement('button');
			button.type = 'button';
			button.className = `season-tab${index === seasonIndex ? ' selected' : ''}`;
			button.textContent = entry.title;
			button.addEventListener('click', () => {
				seasonIndex = index;
				episodeIndex = 0;
				renderShowDetails();
			});
			seasonTabs.appendChild(button);
		});

		episodeRuntimeObserver?.disconnect();
		const runtimes = new Map();
		episodeRuntimeObserver = new IntersectionObserver((entries, observer) => {
			for (const { target, isIntersecting } of entries) {
				if (!isIntersecting) continue;
				observer.unobserve(target);
				showEpisodeRuntime(target, runtimes.get(target));
				runtimes.delete(target);
			}
		}, { root: episodeList });
		episodeList.replaceChildren();
		(season?.episodes || []).forEach((episode, index) => {
			const row = document.createElement('div');
			row.className = `episode${index === episodeIndex ? ' selected' : ''}`;
			row.setAttribute('role', 'option');
			row.setAttribute('aria-selected', String(index === episodeIndex));
			row.innerHTML = '<div><div class="episode-title"></div><div class="episode-info"></div></div><div>▶</div>';
			row.querySelector('.episode-title').textContent = `${episode.episode || index + 1}. ${episode.title}`;
			const info = row.querySelector('.episode-info');
			const seasonCode = String(episode.season ?? season?.season ?? 0).padStart(2, '0');
			const episodeCode = String(episode.episode || index + 1).padStart(2, '0');
			info.textContent = `S${seasonCode}E${episodeCode}`;
			appendEpisodeIndicators(info, episode);
			if (episode.runtime_url) {
				runtimes.set(info, episode);
				episodeRuntimeObserver.observe(info);
			}
			row.addEventListener('click', () => {
				episodeIndex = index;
				openItemDetails(episode);
			});
			episodeList.appendChild(row);
		});
		updateEpisodeIndicators();
		episodeList.querySelector('.episode.selected')?.scrollIntoView({ block: 'nearest' });
		seasonTabs.querySelector('.season-tab.selected')?.scrollIntoView({ inline: 'nearest' });
	}

	function renderEpisodeSidebar() {
		const season = openShow?.seasons?.[seasonIndex];
		const episodes = season?.episodes || [];
		detailsSeasonTitle.textContent = season?.title || `Season ${detailItem?.season ?? ''}`;
		detailsSeasonEpisodes.replaceChildren();
		episodes.forEach((episode, index) => {
			const button = document.createElement('button');
			button.type = 'button';
			button.className = `details-season-episode${index === episodeIndex ? ' selected' : ''}`;
			button.innerHTML = '<span class="details-season-episode-number"></span><span class="details-season-episode-copy"><span class="details-season-episode-title"></span></span>';
			button.querySelector('.details-season-episode-number').textContent = episode.episode || index + 1;
			const title = button.querySelector('.details-season-episode-title');
			title.textContent = episode.title;
			appendEpisodeIndicators(button.querySelector('.details-season-episode-copy'), episode);
			button.addEventListener('click', () => {
				episodeIndex = index;
				openItemDetails(episode);
			});
			detailsSeasonEpisodes.appendChild(button);
		});
		updateEpisodeIndicators();
		detailsSeasonEpisodes.querySelector('.selected')?.scrollIntoView({ block: 'nearest' });
	}

	async function openShowDetails(show, continueEpisode = null) {
		openShow = show;
		detailItem = null;
		const continueSeason = show.seasons.findIndex((season) => season.episodes.includes(continueEpisode));
		seasonIndex = Math.max(0, continueSeason);
		episodeIndex = 0;
		modal.hidden = false;
		if (continueSeason >= 0) openItemDetails(continueEpisode);
		else renderShowDetails();
		try {
			if (!(await refreshWatchHistory()) || openShow !== show) return;
			if (!detailItem) {
				renderShowDetails();
				if (resumeEpisode && seasonIndex === 0 && episodeIndex === 0) detailsResume.focus();
			} else {
				updateEpisodeIndicators();
				updateDetailsPlayLabel();
			}
		} catch (error) {
			console.warn('Could not load episode history:', error);
		}
	}

	function setEpisodeImage(item, tvmazeImage) {
		const images = [tvmazeImage, item.screenshot_url, item.image_url].filter(Boolean);
		function showNextImage() {
			const image = images.shift();
			detailsPoster.onerror = images.length ? showNextImage : null;
			setImage(detailsPoster, image, `${item.title} screenshot`);
		}
		showNextImage();
	}

	async function loadEpisodeMetadata(item) {
		const query = item.tvmaze_query || item.show_title;
		let metadata;
		if (query && Number.isInteger(item.episode) && item.episode > 0) {
			const params = new URLSearchParams({ show: query, season: item.season ?? 0, number: item.episode });
			metadata = await window.fs42Api
				.get(`media-browser/${channelNumber}/episode-metadata?${params}`, { cache: 'no-store' })
				.catch(() => null);
		}
		if (detailItem !== item || modal.hidden) return;
		setEpisodeImage(item, metadata?.image_url);
	}

	function detailResumePosition() {
		if (!detailItem?.history_path) return 0;
		const progress = watchHistory.get(detailItem.history_path);
		return !progress?.finished && progress?.position_seconds > 0 ? progress.position_seconds : 0;
	}

	function updateDetailsPlayLabel() {
		const position = detailResumePosition();
		detailsPlay.textContent = position > 0 ? `▶ Continue · ${episodePositionLabel(position)}` : '▶ Play';
		if (!position && document.activeElement === detailsStartOver) detailsPlay.focus({ preventScroll: true });
		detailsStartOver.hidden = !position;
		detailsHelp.textContent = position > 0
			? detailItem?.type === 'episode'
				? '← → playback option · ↑ ↓ episode · OK select · Back episodes'
				: '← → playback option · OK select · Back close'
			: detailItem?.type === 'episode' ? '↑ ↓ episode · OK play · Back episodes' : 'OK play · Back close';
	}

	function openItemDetails(item) {
		if (!item) return;
		detailItem = item;
		modal.classList.add('item-detail-open');
		detailsResume.hidden = true;
		const isEpisode = item.type === 'episode' && Boolean(openShow);
		modal.classList.toggle('episode-detail-open', isEpisode);
		modal.hidden = false;
		detailsShowName.hidden = !isEpisode;
		detailsShowName.textContent = isEpisode ? item.show_title || openShow.title : '';
		detailsType.textContent = isEpisode
			? `SEASON ${item.season ?? 0} · EPISODE ${item.episode || episodeIndex + 1}`
			: 'FILM';
		detailsTitle.textContent = item.tmdb_title || item.title;
		detailsMeta.innerHTML = metadataParts(item).join('<span>•</span>');
		detailsMeta.hidden = isEpisode;
		if (item.movie_path) {
			appendEpisodeIndicators(detailsMeta, item);
			updateEpisodeIndicators();
		}
		detailsDescription.hidden = true;
		detailsPoster.onerror = null;
		setImage(detailsPoster, item.image_url, `${item.title} ${isEpisode ? 'artwork' : 'poster'}`);
		if (isEpisode) loadEpisodeMetadata(item);
		detailsPlay.hidden = false;
		updateDetailsPlayLabel();
		detailsEpisodeSidebar.hidden = !isEpisode;
		if (isEpisode) {
			const episodes = openShow.seasons?.[seasonIndex]?.episodes || [];
			const selectedIndex = episodes.indexOf(item);
			if (selectedIndex >= 0) episodeIndex = selectedIndex;
			renderEpisodeSidebar();
		}
		seasonTabs.hidden = true;
		episodeList.hidden = true;
		detailsHelp.hidden = false;
		detailsPlay.focus({ preventScroll: true });
	}

	function closeDetails() {
		if (detailItem && openShow) {
			detailItem = null;
			renderShowDetails();
			return;
		}
		detailsResume.blur();
		modal.hidden = true;
		modal.classList.remove('item-detail-open', 'episode-detail-open');
		detailItem = null;
		openShow = null;
		applyPendingCatalog();
	}

	function moveSeason(step) {
		if (!openShow?.seasons?.length) return;
		seasonIndex = (seasonIndex + step + openShow.seasons.length) % openShow.seasons.length;
		episodeIndex = 0;
		renderShowDetails();
	}

	function moveEpisode(step) {
		const episodes = openShow?.seasons?.[seasonIndex]?.episodes || [];
		if (!episodes.length) return;
		episodeIndex = (episodeIndex + step + episodes.length) % episodes.length;
		renderShowDetails();
	}

	function moveDetailEpisode(step) {
		const episodes = openShow?.seasons?.[seasonIndex]?.episodes || [];
		if (!episodes.length) return;
		episodeIndex = (episodeIndex + step + episodes.length) % episodes.length;
		openItemDetails(episodes[episodeIndex]);
	}

	function activateSelection() {
		const item = currentItem();
		if (item?.continueMedia && item.show) openShowDetails(item.show, item.continueMedia);
		else if (item?.continueMedia) openItemDetails(item.continueMedia);
		else if (item?.type === 'show') openShowDetails(item);
		else openItemDetails(item);
	}

	function activateEpisode() {
		openItemDetails(openShow?.seasons?.[seasonIndex]?.episodes?.[episodeIndex]);
	}

	document.addEventListener('keydown', (event) => {
		if (event.key === 'Escape' && libraryMenuToggle.getAttribute('aria-expanded') === 'true') {
			event.preventDefault();
			setLibraryMenuOpen(false, true);
			return;
		}
		if (event.isTrusted && (event.target === libraryMenuToggle
			|| (libraryMenuToggle.getAttribute('aria-expanded') === 'true' && libraryNavigation.contains(event.target)))
			&& (event.key === 'Enter' || event.key === ' ')) return;
		if (event.key === 'MediaPlay' || event.key === 'MediaPause') {
			if (browserSession && countdown.hidden) {
				if (event.key === 'MediaPlay') browserVideo.play().catch(showBrowserVideoError);
				else browserVideo.pause();
			}
			return;
		}
		if (event.key === 'MediaStop') {
			if (browserSession) {
				event.preventDefault();
				stopBrowserPlayback();
			}
			return;
		}
		if (!countdown.hidden) {
			event.preventDefault();
			if (event.key === 'Enter' || event.key === 'Escape') cancelAutoplayCountdown();
			return;
		}
		if (browserSession) {
			if (event.key === 'Escape') {
				event.preventDefault();
				stopBrowserPlayback();
			} else if (event.key === 'Enter' || event.key === ' ') {
				if (event.isTrusted) return;
				event.preventDefault();
				if (browserVideo.paused) browserVideo.play().catch(showBrowserVideoError);
				else browserVideo.pause();
			} else if (['NavLeft', 'NavRight'].includes(event.key) && Number.isFinite(browserVideo.duration)) {
				event.preventDefault();
				const step = event.key === 'NavLeft' ? -10 : 10;
				browserVideo.currentTime = Math.max(0, Math.min(browserVideo.duration, browserVideo.currentTime + step));
			}
			return;
		}
		const isSearchKey = event.key.length === 1 && !event.ctrlKey && !event.metaKey && !event.altKey;
		const searchInput = librarySearches.get(libraryFilter)?.input;
		if (searchInput && !openShow && !detailItem
			&& (document.activeElement === searchInput || event.target === searchInput)
			&& (event.key === 'ArrowDown' || event.key === 'PageDown')) {
			event.preventDefault();
			const firstResult = railsElement.querySelector('.media-card');
			if (firstResult) {
				rowIndex = 0;
				itemIndexes[0] = 0;
				renderSelection();
				firstResult.focus({ preventScroll: true });
			}
			return;
		}
		if (
			searchInput &&
			!openShow &&
			!detailItem &&
			event.target !== searchInput &&
			(isSearchKey || event.key === 'Backspace' || event.key === 'Delete')
		) {
			event.preventDefault();
			libraryNavActive = false;
			typeIntoLibrarySearch(searchInput, event.key);
			return;
		}
		if (!['PageUp', 'PageDown', 'NavLeft', 'NavRight', 'ArrowUp', 'ArrowDown', 'ArrowLeft', 'ArrowRight', 'Enter', 'Escape'].includes(event.key)) return;
		if (
			event.target === searchInput &&
			!['PageUp', 'PageDown', 'NavLeft', 'NavRight', 'Enter', 'Escape'].includes(event.key)
		) return;
		event.preventDefault();
		const key = ({ ArrowUp: 'PageUp', ArrowDown: 'PageDown', ArrowLeft: 'NavLeft', ArrowRight: 'NavRight' })[event.key] || event.key;
		if (libraryFilter === 'settings' && key === 'Escape' && confirmCatalogClear) {
			resetCatalogConfirmation();
			return;
		}
		if (libraryFilter === 'settings' && key === 'Escape' && confirmHistoryAction) {
			resetHistoryConfirmation();
			return;
		}
		if (libraryFilter === 'settings' && key === 'Escape' && (!progressPanel.hidden || !displayPanel.hidden)) {
			openSettingsMenu();
			return;
		}
		if (detailItem) {
			if (key === 'Escape') closeDetails();
			else if (detailItem.type === 'episode' && key === 'PageUp') moveDetailEpisode(-1);
			else if (detailItem.type === 'episode' && key === 'PageDown') moveDetailEpisode(1);
			else if (!detailsStartOver.hidden && key === 'NavLeft') detailsPlay.focus({ preventScroll: true });
			else if (!detailsStartOver.hidden && key === 'NavRight') detailsStartOver.focus({ preventScroll: true });
			else if (key === 'Enter') {
				const action = !detailsStartOver.hidden && document.activeElement === detailsStartOver
					? detailsStartOver : detailsPlay;
				action.click();
			}
			return;
		}
		if (key === 'Escape' && !openShow && libraryFilter !== 'all') {
			libraryNavActive = false;
			libraryNavIndex = 0;
			selectLibrary('all');
			return;
		}
		if (libraryNavActive) {
			if (key === 'NavLeft') moveLibraryNavigation(-1);
			else if (key === 'NavRight') moveLibraryNavigation(1);
			else if (key === 'Enter') activateLibraryNavigation();
			else if (key === 'PageDown' || key === 'Escape') {
				libraryNavActive = false;
				if (libraryFilter === 'settings') {
					if (!progressPanel.hidden) selectSettingsItem(settingsIndex);
					else if (!displayPanel.hidden) focusSettingsControl(displayCategories.firstElementChild);
					else openSettingsMenu();
				}
				else if (rows.length) renderSelection();
				renderLibraryNavigation();
			}
			return;
		}
		if (libraryFilter === 'settings') {
			const active = document.activeElement;
			const action = librarySettings.contains(active) ? active : settingsFocusedControl;
			if (!displayPanel.hidden) {
				const choices = [displayBack, ...displayCategories.children];
				const index = Math.max(0, choices.indexOf(action));
				if (key === 'Enter') choices[index].click();
				else if (['PageUp', 'PageDown', 'NavLeft', 'NavRight'].includes(key)) {
					const up = key === 'PageUp' || key === 'NavLeft';
					const next = Math.max(0, Math.min(index + (up ? -1 : 1), choices.length - 1));
					focusSettingsControl(choices[next]);
				}
				return;
			}
			if (!settingsMenu.hidden) {
				const index = Math.max(0, settingsMenuControls.indexOf(action));
				const control = settingsMenuControls[index];
				const field = catalogPollFields.get(control);
				if (field && (key === 'NavLeft' || key === 'NavRight')) {
					saveCatalogPollingField(control, catalogPolling[field.key] + (key === 'NavLeft' ? -field.increment : field.increment));
					return;
				}
				const up = key === 'NavLeft' || key === 'PageUp';
				const down = key === 'NavRight' || key === 'PageDown';
				if (key === 'Enter') {
					if (field) saveCatalogPollingField(control, control.valueAsNumber);
					else control.click();
				}
				else if (key === 'PageUp' && index === 0) {
					libraryNavActive = true;
					libraryNavIndex = libraryNavItems.findIndex((item) => item.dataset.libraryFilter === 'settings');
					action?.classList.remove('remote-focused');
					action?.blur();
					renderLibraryNavigation();
				} else if (up || down) {
					const next = Math.max(0, Math.min(index + (up ? -1 : 1), settingsMenuControls.length - 1));
					focusSettingsControl(settingsMenuControls[next]);
				}
				return;
			}
			if (action === settingsBack && key === 'Enter') {
				openSettingsMenu();
			} else if (action === settingsBack && key === 'PageDown') {
				selectSettingsItem(0);
			} else if (settingsActionButtons.includes(action)) {
				if (key === 'Enter') action.click();
				else if (key === 'NavLeft' || key === 'NavRight') {
					const visible = settingsActionButtons.filter((button) => !button.hidden);
					const delta = key === 'NavLeft' ? -1 : 1;
					visible[visible.indexOf(action) + delta]?.focus();
				} else if (key === 'PageUp' || key === 'PageDown') selectSettingsItem(settingsIndex);
			} else if (key === 'PageUp' && settingsIndex === 0) {
				libraryNavActive = true;
				libraryNavIndex = libraryNavItems.findIndex((item) => item.dataset.libraryFilter === 'settings');
				action?.classList.remove('remote-focused');
				action?.blur();
				renderLibraryNavigation();
			} else if (!progressPanel.hidden && (key === 'PageUp' || key === 'PageDown')) {
				selectSettingsItem(settingsIndex + (key === 'PageUp' ? -1 : 1));
			} else if (!progressPanel.hidden && settingsItems.length && (key === 'Enter' || key === 'NavRight')) settingsRestart.focus();
			return;
		}
		if (openShow) {
			// The TV remote dispatches key events on document.
			if (document.activeElement === detailsResume) {
				if (key === 'Enter') detailsResume.click();
				else if (key === 'Escape') closeDetails();
				else if (key === 'PageDown') {
					detailsResume.blur();
					const resumeSeasonIndex = openShow.seasons.findIndex((season) => season.episodes.includes(resumeEpisode));
					if (resumeSeasonIndex !== -1) {
						seasonIndex = resumeSeasonIndex;
						episodeIndex = openShow.seasons[seasonIndex].episodes.indexOf(resumeEpisode);
						renderShowDetails();
					}
				} else if (key === 'NavLeft' || key === 'NavRight') {
					detailsResume.blur();
					moveSeason(key === 'NavLeft' ? -1 : 1);
				}
				return;
			}
			if (key === 'Escape') closeDetails();
			else if (key === 'NavLeft') moveSeason(-1);
			else if (key === 'NavRight') moveSeason(1);
			else if (key === 'PageUp' && episodeIndex === 0 && resumeEpisode) detailsResume.focus();
			else if (key === 'PageUp') moveEpisode(-1);
			else if (key === 'PageDown') moveEpisode(1);
			else if (key === 'Enter') activateEpisode();
			return;
		}
		if (libraryFilter !== 'all' && key === 'PageUp') {
			if (!moveGridSelection(-1)) {
				libraryNavActive = true;
				libraryNavIndex = Math.max(0, libraryNavItems.findIndex((item) => item.dataset.libraryFilter === libraryFilter));
				renderLibraryNavigation();
			}
		} else if (libraryFilter !== 'all' && key === 'PageDown') {
			moveGridSelection(1);
		} else if (key === 'PageUp' && rowIndex === 0) {
			libraryNavActive = true;
			libraryNavIndex = Math.max(0, libraryNavItems.findIndex((item) => item.dataset.libraryFilter === libraryFilter));
			renderLibraryNavigation();
		} else if (key === 'PageUp') moveRow(-1);
		else if (key === 'PageDown') moveRow(1);
		else if (key === 'NavLeft') moveItem(-1);
		else if (key === 'NavRight') moveItem(1);
		else if (key === 'Enter') activateSelection();
	});

	heroAction.addEventListener('click', activateSelection);
	detailsClose.addEventListener('click', closeDetails);
	detailsPlay.addEventListener('click', () => playItem(detailItem, openShow, detailResumePosition() > 0));
	detailsStartOver.addEventListener('click', () => playItem(detailItem, openShow));
	detailsResume.addEventListener('focus', () => modal.classList.add('resume-focused'));
	detailsResume.addEventListener('blur', () => modal.classList.remove('resume-focused'));
	detailsResume.addEventListener('click', () => playItem(resumeEpisode, openShow, true));
	settingsRestart.addEventListener('click', () => {
		const item = settingsItems[settingsIndex];
		if (!item) return;
		if (settingsKind === 'movies') playItem(item);
		else playItem(showEpisodes(item)[0], item);
	});
	resetProgressButton.addEventListener('click', () => changeSettingsHistory('reset'));
	clearHistoryButton.addEventListener('click', () => changeSettingsHistory('clear'));
	resetProgressButton.addEventListener('blur', resetHistoryConfirmation);
	clearHistoryButton.addEventListener('blur', resetHistoryConfirmation);
	showProgressButton.addEventListener('click', () => openProgressSettings('shows'));
	movieProgressButton.addEventListener('click', () => openProgressSettings('movies'));
	displayButton.addEventListener('click', openDisplaySettings);
	displayBack.addEventListener('click', openSettingsMenu);
	settingsBack.addEventListener('click', openSettingsMenu);
	autoplaySwitch.addEventListener('click', () => {
		autoplayEnabled = !autoplayEnabled;
		autoplaySwitch.setAttribute('aria-checked', String(autoplayEnabled));
		try {
			localStorage.setItem(autoplayKey, autoplayEnabled ? 'on' : 'off');
		} catch (error) {
			console.warn('Could not save the autoplay preference:', error);
		}
	});
	browserPlaybackSwitch.addEventListener('click', () => {
		browserPlaybackEnabled = !browserPlaybackEnabled;
		browserPlaybackSwitch.setAttribute('aria-checked', String(browserPlaybackEnabled));
		try {
			localStorage.setItem(browserPlaybackKey, browserPlaybackEnabled ? 'on' : 'off');
		} catch (error) {
			console.warn('Could not save the browser playback preference:', error);
		}
	});
	countdownCancel.addEventListener('click', cancelAutoplayCountdown);
	refreshCatalogButton.addEventListener('click', () => manageCatalogCache('refresh'));
	clearCatalogButton.addEventListener('click', () => manageCatalogCache('clear'));
	clearCatalogButton.addEventListener('blur', resetCatalogConfirmation);
	window.addEventListener('myflix-episode-countdown', showAutoplayCountdown);
	window.addEventListener('myflix-playback-return', restorePlaybackPage);
	window.addEventListener('myflix-channel-enter', () => {
		setLibraryMenuOpen(false);
		if (browserSession) stopBrowserPlayback();
		if (!modal.hidden) {
			detailItem = null;
			closeDetails();
		}
		countdown.hidden = true;
		focusBeforeCountdown = null;
		resetCatalogConfirmation();
		resetHistoryConfirmation();
		libraryNavActive = false;
		libraryNavIndex = 0;
		for (const { input } of librarySearches.values()) input.value = '';
		if (catalogRevision !== null) selectLibrary('all');
		railsElement.scrollTop = 0;
		restorePlaybackPage();
	});
	hero.addEventListener('dblclick', activateSelection);

	async function loadStationName() {
		loadingStationName.textContent = '';
		if (!Number.isInteger(channelNumber)) return;
		try {
			const response = await window.fs42Api.get('stations');
			const entry = (response.stations || []).find((candidate) => {
				const station = candidate.station_conf || candidate;
				return Number(station.channel_number) === channelNumber;
			});
			const station = entry?.station_conf || entry;
			if (station?.network_name) loadingStationName.textContent = station.network_name;
		} catch (error) {
			console.warn(`Could not load the name for channel ${channelNumber}:`, error);
		}
	}

	function applyPendingCatalog() {
		if (!catalogRefreshPending || !modal.hidden || selecting) return;
		catalogRefreshPending = false;
		if (libraryFilter === 'settings') {
			if (!displayPanel.hidden) renderDisplayCategories();
			else if (!progressPanel.hidden) refreshSettingsItems();
		} else selectLibrary(libraryFilter, true);
	}

	function acceptCatalogRows(response) {
		if (!Array.isArray(response.rows) || response.revision === catalogRevision) return;
		catalogRevision = response.revision;
		allRows = addMovieGenreRows(response.rows.filter((row) => row.items?.length));
		catalogRefreshPending = true;
		applyPendingCatalog();
	}

	async function pollCatalogStatus(url, threads) {
		let latest;
		const checks = Array.from({ length: threads }, async () => {
			latest = await window.fs42Api.get(`${url}&status_only=true`, { cache: 'no-store' });
		});
		const results = await Promise.allSettled(checks);
		if (!latest) throw results[0].reason;
		return latest;
	}

	async function waitForCatalogRefresh(response, reportProgress = null) {
		const poll = ++catalogPoll;
		while (response.refreshing && response.revision) {
			reportProgress?.(response.progress);
			const interval = reportProgress ? catalogPolling.pause : 1000;
			if (interval > 0) await new Promise((resolve) => setTimeout(resolve, interval));
			if (poll !== catalogPoll) return;
			const url = `media-browser/${channelNumber}?since=${encodeURIComponent(catalogRevision || 'missing')}`;
			response = reportProgress
				? await pollCatalogStatus(url, catalogPolling.threads)
				: await window.fs42Api.get(url, { cache: 'no-store' });
			if (poll !== catalogPoll) return;
			if (reportProgress && response.revision !== catalogRevision) {
				response = await window.fs42Api.get(url, { cache: 'no-store' });
			}
			if (poll !== catalogPoll) return;
			acceptCatalogRows(response);
		}
		if (response.refresh_error) throw new Error(response.refresh_error);
		return response;
	}

	function resetCatalogConfirmation() {
		if (confirmCatalogClear) catalogStatus.hidden = true;
		confirmCatalogClear = false;
		clearCatalogLabel.textContent = 'Clear Cache';
	}

	function updateCatalogProgress(progress) {
		const media = { metadata: 'movies', episodes: 'episodes' }[progress?.phase];
		if (media && progress.total > 0) {
			catalogProgress.max = progress.total;
			catalogProgress.value = progress.completed;
			const percent = Math.floor(progress.completed * 100 / progress.total);
			const count = `${percent}% · ${progress.completed} of ${progress.total} ${media} checked`;
			catalogStatus.textContent = progress.title ? `${count} · Checking ${progress.title}` : count;
		} else {
			catalogProgress.removeAttribute('value');
		}
	}

	async function manageCatalogCache(action) {
		if (catalogActionInFlight) return;
		if (action === 'clear' && !confirmCatalogClear) {
			confirmCatalogClear = true;
			clearCatalogLabel.textContent = 'Confirm Clear Cache';
			catalogStatus.textContent = 'Deletes cached catalog and metadata. Keeps watch history. Press OK to confirm.';
			catalogStatus.hidden = false;
			return;
		}
		resetCatalogConfirmation();
		catalogActionInFlight = true;
		const clear = action === 'clear';
		catalogStatus.textContent = clear ? 'Clearing the cache…' : 'Scanning for library changes…';
		catalogStatus.hidden = false;
		catalogProgress.removeAttribute('value');
		catalogProgress.hidden = clear;
		try {
			if (clear) ++catalogPoll;
			const query = clear ? '' : `?threads=${catalogPolling.threads}`;
			const response = await window.fs42Api.post(`media-browser/${channelNumber}/catalog-cache/${action}${query}`, {});
			if (clear) {
				catalogRevision = null;
				catalogRefreshPending = false;
				catalogStatus.textContent = 'Cache cleared. Select Refresh Catalog to reload missing data.';
			} else {
				const result = await waitForCatalogRefresh(response, updateCatalogProgress);
				catalogStatus.textContent = result?.caching_durations
					? 'Catalog refreshed. Missing durations are being cached in the background.'
					: 'Catalog refreshed.';
			}
		} catch (error) {
			catalogStatus.textContent = error.detail || error.message || 'Could not refresh the catalog.';
		} finally {
			catalogProgress.hidden = true;
			catalogActionInFlight = false;
		}
	}

	async function loadCatalog() {
		renderSkeletonRails();
		if (!Number.isInteger(channelNumber)) {
			railsElement.replaceChildren();
			message.classList.remove('loading');
			message.textContent = 'No channel number provided. Add ?channel=XX to the URL.';
			message.classList.add('error');
			return;
		}
		channelLabel.textContent = `CH ${channelNumber}`;
		loadStationName();
		const historyRequest = refreshWatchHistory().catch((error) => {
			console.warn('Could not load Continue Watching:', error);
		});
		try {
			const response = await window.fs42Api.get(`media-browser/${channelNumber}`, { cache: 'no-store' });
			stationTitle.textContent = response.network_name || `Channel ${channelNumber}`;
			document.title = `${stationTitle.textContent} · Media Browser`;
			allRows = addMovieGenreRows((response.rows || []).filter((row) => row.items?.length));
			catalogRevision = response.revision;
			selectLibrary('all');
			app.setAttribute('aria-busy', 'false');
			message.classList.remove('loading');
			message.hidden = true;
			waitForCatalogRefresh(response).catch((error) => console.warn('Could not refresh the cached MyFlix catalog:', error));
			await historyRequest;
			await restoreSavedPlaybackView();
		} catch (error) {
			railsElement.replaceChildren();
			railsElement.classList.remove('skeleton-rails');
			message.classList.remove('loading');
			message.textContent = error.detail || error.message || 'Could not load the media library.';
			message.classList.add('error');
		}
	}

	loadCatalog();
})();
