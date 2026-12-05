import logging
import re
import threading
import unicodedata
from urllib.parse import urljoin
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright
from datetime import datetime, timezone
from typing import List, Dict, Any, Optional
import time
import requests

from client.api_client import ApiClient

logger = logging.getLogger(__name__)

_live_scrape_lock = threading.Lock()

GENERIC_EVENT_WORDS = {
    'fight', 'night', 'edition', 'live', 'road', 'ufc', 'freedom', 'vs', 'event', 'series'
}


def _normalize_text(text: str) -> str:
    if not text:
        return ""
    decomposed = unicodedata.normalize("NFKD", text)
    ascii_only = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return re.sub(r"[^a-z0-9\s]", " ", ascii_only.lower()).strip()


def _extract_event_tokens(text: str) -> set:
    norm = _normalize_text(text)
    return {w for w in norm.split() if len(w) >= 3 and w not in GENERIC_EVENT_WORDS}


def _events_match(ev_name: str, cand_name: str) -> bool:
    ev_norm = _normalize_text(ev_name)
    cand_norm = _normalize_text(cand_name)
    ev_num = re.search(r'\b(\d{3})\b', ev_norm)
    cand_num = re.search(r'\b(\d{3})\b', cand_norm)
    if ev_num and cand_num:
        return ev_num.group(1) == cand_num.group(1)
    ev_words = _extract_event_tokens(ev_norm)
    cand_words = _extract_event_tokens(cand_norm)
    return bool(ev_words and cand_words and ev_words.intersection(cand_words))


def _is_midnight_utc(iso_str: Optional[str]) -> bool:
    return bool(iso_str and iso_str.endswith("T00:00:00Z"))


def fetch_ufc_com_event_times() -> List[Dict[str, str]]:
    """Fetch exact UTC start timestamps for upcoming/recent events from UFC.com."""
    results: List[Dict[str, str]] = []
    try:
        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
            'Accept-Language': 'en-US,en;q=0.9',
        }
        r = requests.get('https://www.ufc.com/events', headers=headers, timeout=15)
        if r.status_code != 200:
            logger.warning(f"UFC.com events page returned status {r.status_code}")
            return results

        soup = BeautifulSoup(r.text, 'html.parser')
        for card in soup.select('.c-card-event--result'):
            headline_el = card.select_one('.c-card-event--result__headline')
            date_el = card.select_one('.c-card-event--result__date')
            link_el = card.select_one('a[href]')
            if not date_el:
                continue

            timestamps = []
            for attr in ('data-early-card-timestamp', 'data-prelims-card-timestamp', 'data-main-card-timestamp'):
                raw = (date_el.get(attr) or '').strip()
                if raw.isdigit():
                    timestamps.append(int(raw))
            if not timestamps:
                continue

            earliest_ts = min(timestamps)
            iso_utc = datetime.fromtimestamp(earliest_ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

            headline = headline_el.text.strip() if headline_el else ""
            href_slug = (link_el.get('href') or '').replace('-', ' ').replace('/', ' ') if link_el else ""
            combined_name = f"{headline} {href_slug}".strip()
            results.append({
                "name": combined_name,
                "headline": headline,
                "eventDate": iso_utc,
            })
    except Exception as e:
        logger.warning(f"Failed to fetch exact times from UFC.com: {e}")
    return results


def apply_exact_event_times(events_to_process: List[Dict[str, Any]]) -> None:
    """Enrich eventDate values with exact UTC start times from UFC.com (primary) and ESPN (fallback)."""
    # --- 1. Primary: UFC.com exact Unix timestamps ---
    logger.info("Fetching exact event start times from UFC.com...")
    ufc_com_events = fetch_ufc_com_event_times()
    matched_count = 0
    for ufc_ev in ufc_com_events:
        ufc_date_str = ufc_ev['eventDate']
        ufc_date_obj = datetime.strptime(ufc_date_str[:10], "%Y-%m-%d")
        for ev in events_to_process:
            if not ev.get('eventDate') or not _is_midnight_utc(ev['eventDate']):
                continue
            ev_date_obj = datetime.strptime(ev['eventDate'][:10], "%Y-%m-%d")
            if abs((ufc_date_obj - ev_date_obj).days) <= 2 and _events_match(ev.get('name', ''), ufc_ev['name']):
                logger.info(f"Matched UFC.com exact time for {ev['name']} ({ufc_ev['headline']}): {ufc_date_str}")
                ev['eventDate'] = ufc_date_str
                matched_count += 1
                break

    # --- 2. Secondary fallback: ESPN API (only for events still lacking an exact time) ---
    unmatched = [ev for ev in events_to_process if ev.get('eventDate') and _is_midnight_utc(ev['eventDate'])]
    if not unmatched:
        logger.info(f"All {matched_count} events matched exact start times via UFC.com; skipping ESPN fallback.")
        return

    logger.info(f"{len(unmatched)} event(s) still need exact times; attempting ESPN API fallback...")
    espn_headers = {
        'User-Agent': 'curl/8.4.0',
        'Accept': 'application/json',
        'Accept-Language': 'en-US,en;q=0.9',
    }
    try:
        current_year = datetime.now().year
        espn_events = []
        for year in [current_year, current_year + 1]:
            url = f'https://site.api.espn.com/apis/site/v2/sports/mma/ufc/scoreboard?dates={year}'
            r = requests.get(url, headers=espn_headers, timeout=10)
            if r.status_code == 200:
                try:
                    espn_events.extend(r.json().get('events', []))
                except ValueError:
                    logger.warning(f"ESPN returned non-JSON response for {year}")
            else:
                logger.warning(f"Failed to fetch ESPN events for {year}. Status code: {r.status_code}")

        for espn_ev in espn_events:
            espn_exact_date = espn_ev.get('date')
            if not espn_exact_date:
                continue
            try:
                parsed_espn_time = datetime.strptime(espn_exact_date, "%Y-%m-%dT%H:%MZ")
                espn_exact_date = parsed_espn_time.strftime("%Y-%m-%dT%H:%M:%SZ")
            except ValueError:
                pass
            espn_date_obj = datetime.strptime(espn_exact_date[:10], "%Y-%m-%d")

            for ev in unmatched:
                if not _is_midnight_utc(ev.get('eventDate')):
                    continue
                ev_date_obj = datetime.strptime(ev['eventDate'][:10], "%Y-%m-%d")
                if abs((espn_date_obj - ev_date_obj).days) <= 2 and _events_match(ev.get('name', ''), espn_ev.get('name', '')):
                    logger.info(f"Matched ESPN fallback time for {ev['name']} (ESPN: {espn_ev.get('name')}): {espn_exact_date}")
                    ev['eventDate'] = espn_exact_date
                    break
    except Exception as e:
        logger.warning(f"Failed to fetch exact time from ESPN API fallback: {e}")

class UFCStatsScraper:
    def __init__(self):
        self.base_url = "http://ufcstats.com"
        self.completed_url = f"{self.base_url}/statistics/events/completed?page=all"
        self.upcoming_url = f"{self.base_url}/statistics/events/upcoming?page=all"
        self.api_client = ApiClient()

    def scrape_events(self, p, url: str, default_status: str) -> List[Dict[str, Any]]:
        """Scrape the events page."""
        logger.info(f"Scraping events list from {url}...")
        
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.goto(url)
        
        # Wait for the anti-bot check to clear and the main table to appear
        page.wait_for_selector('.b-statistics__table-events', timeout=30000)
        
        html = page.content()
        soup = BeautifulSoup(html, 'html.parser')
        
        events_data = []
        rows = soup.select('.b-statistics__table-events tr.b-statistics__table-row')
        
        # Skip the header row (index 0) and the first row which is upcoming event
        for row in rows[1:]:
            columns = row.select('td')
            if not columns:
                continue
            
            link_tag = columns[0].select_one('a')
            if not link_tag:
                continue
                
            name = link_tag.text.strip()
            event_url = urljoin(url, link_tag['href'].strip())
            
            date_tag = columns[0].select_one('.b-statistics__date')
            date_str = date_tag.text.strip() if date_tag else None
            
            location = columns[1].text.strip().replace('\n', ' ') if len(columns) > 1 else None
            
            status = default_status
            iso_date_str = None
            if date_str:
                try:
                    event_date = datetime.strptime(date_str, "%B %d, %Y")
                    # Add UTC timezone info for ISO-8601 compatibility with OffsetDateTime
                    iso_date_str = event_date.isoformat() + "Z"
                except Exception:
                    pass
            
            events_data.append({
                "name": name,
                "eventDate": iso_date_str,
                "location": location,
                "url": event_url,
                "status": status
            })
            
        browser.close()
        return events_data

    def scrape_fight_card(self, p, event_url: str, event_status: str = "COMPLETED") -> List[Dict[str, Any]]:
        """Scrape the fights for a specific event URL."""
        event_url = urljoin(self.base_url, event_url.strip())
        logger.info(f"Scraping fight card from {event_url}...")
        
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.goto(event_url)
        page.wait_for_selector('.b-fight-details__table', timeout=30000)
        
        html = page.content()
        soup = BeautifulSoup(html, 'html.parser')
        
        fights_data = []
        
        for idx, row in enumerate(soup.select('tbody tr')):
            cols = row.select('td')
            if not cols or len(cols) < 2:
                continue
                
            fighters = cols[1].select('a')
            if len(fighters) < 2:
                continue
                
            fighter1_name = fighters[0].text.strip()
            fighter2_name = fighters[1].text.strip()
            fighter1_url = urljoin(event_url, fighters[0]['href'].strip())
            fighter2_url = urljoin(event_url, fighters[1]['href'].strip())
            
            weight_class = cols[6].text.strip() if len(cols) > 6 else None
            
            # Additional details like method, round, time for COMPLETED fights
            method = cols[7].select_one('p').text.strip() if len(cols) > 7 and cols[7].select_one('p') else None
            win_round = cols[8].select_one('p').text.strip() if len(cols) > 8 and cols[8].select_one('p') else None
            time = cols[9].select_one('p').text.strip() if len(cols) > 9 and cols[9].select_one('p') else None
            
            winner = None
            is_draw = False
            is_nc = False
            br_found = False
            for child in cols[0].children:
                if child.name == 'br':
                    br_found = True
                    continue
                
                if child.name:
                    badge_text = child.text.strip().lower()
                    if "win" in badge_text:
                        if not br_found:
                            winner = fighter1_name
                        else:
                            winner = fighter2_name
                        break
                    elif "draw" in badge_text:
                        is_draw = True
                        break
                    elif "nc" in badge_text:
                        is_nc = True
                        break
                        
            if is_draw:
                winner = "Draw"
            elif is_nc:
                winner = "No Contest"
                    
            fight_status = event_status
            if event_status == "COMPLETED" and not winner:
                fight_status = "UPCOMING"
            elif event_status == "UPCOMING":
                fight_status = "UPCOMING"
            
            fights_data.append({
                "fighter1Name": fighter1_name,
                "fighter2Name": fighter2_name,
                "weightClass": weight_class,
                "isMainEvent": idx == 0,
                "fightOrder": idx,
                "resultWinner": winner,
                "resultMethod": method,
                "resultRound": win_round,
                "resultTime": time,
                "fighter1Url": fighter1_url,
                "fighter2Url": fighter2_url,
                "status": fight_status
            })
            
        browser.close()
        return fights_data

    def scrape_fighter_stats(self, p, fighter_url: str) -> Dict[str, Any]:
        """Scrape detailed fighter stats to match the ML model ufc-master.csv format."""
        fighter_url = urljoin(self.base_url, fighter_url.strip())
        logger.info(f"Scraping fighter stats from {fighter_url}...")
        
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.goto(fighter_url)
        page.wait_for_selector('.b-list__info-box-left', timeout=30000)
        
        soup = BeautifulSoup(page.content(), 'html.parser')
        
        stats = {
            "name": soup.select_one('.b-content__title-highlight').text.strip() if soup.select_one('.b-content__title-highlight') else "Unknown",
            "Wins": 0, "Losses": 0, "Draws": 0,
            "WinsByKO": 0, "WinsBySubmission": 0, "WinsByDecision": 0,
            "CurrentWinStreak": 0, "CurrentLoseStreak": 0, "LongestWinStreak": 0,
            "TotalRoundsFought": 0
        }
        
        # Physical stats and Career averages
        info_items = soup.select('.b-list__box-list-item')
        for item in info_items:
            text = item.text.strip().replace('  ', '').replace('\n', '')
            if "Height:" in text:
                stats['Height'] = text.replace("Height:", "").strip()
            elif "Weight:" in text:
                stats['Weight'] = text.replace("Weight:", "").strip()
            elif "Reach:" in text:
                stats['Reach'] = text.replace("Reach:", "").strip()
            elif "STANCE:" in text:
                stats['Stance'] = text.replace("STANCE:", "").strip()
            elif "DOB:" in text:
                stats['DOB'] = text.replace("DOB:", "").strip()
            elif "SLpM:" in text:
                stats['AvgSigStrLanded'] = text.replace("SLpM:", "").strip()
            elif "Str. Acc.:" in text:
                stats['AvgSigStrPct'] = text.replace("Str. Acc.:", "").replace("%", "").strip()
            elif "SApM:" in text:
                stats['SApM'] = text.replace("SApM:", "").strip()
            elif "Str. Def:" in text:
                stats['StrDef'] = text.replace("Str. Def:", "").replace("%", "").strip()
            elif "TD Avg.:" in text:
                stats['AvgTDLanded'] = text.replace("TD Avg.:", "").strip()
            elif "TD Acc.:" in text:
                stats['AvgTDPct'] = text.replace("TD Acc.:", "").replace("%", "").strip()
            elif "TD Def.:" in text:
                stats['TDDef'] = text.replace("TD Def.:", "").replace("%", "").strip()
            elif "Sub. Avg.:" in text:
                stats['AvgSubAtt'] = text.replace("Sub. Avg.:", "").strip()
                
        # Fight History Parsing (for streaks, method of wins, rounds fought)
        history_rows = soup.select('.b-fight-details__table-row.b-fight-details__table-row__hover.js-fight-details-click')
        
        current_win_streak = 0
        current_lose_streak = 0
        streak_broken = False
        longest_win_streak = 0
        temp_win_streak = 0
        
        for row in history_rows:
            cols = row.select('td')
            if not cols or len(cols) < 10:
                continue
                
            # Result: win/loss/draw/nc
            result_flag = cols[0].select_one('.b-flag__text')
            result = result_flag.text.strip().lower() if result_flag else ""
            
            # Method of victory (KO/TKO, SUB, DEC)
            method_p = cols[7].select_one('p')
            method = method_p.text.strip().lower() if method_p else ""
            
            # Rounds fought in this match
            rnd_p = cols[8].select_one('p')
            if rnd_p and rnd_p.text.strip().isdigit():
                stats["TotalRoundsFought"] += int(rnd_p.text.strip())
                
            if result == 'win':
                stats['Wins'] += 1
                temp_win_streak += 1
                if temp_win_streak > longest_win_streak:
                    longest_win_streak = temp_win_streak
                
                if not streak_broken:
                    current_win_streak += 1
                else:
                    streak_broken = True
                    
                if "ko" in method or "tko" in method:
                    stats['WinsByKO'] += 1
                elif "sub" in method:
                    stats['WinsBySubmission'] += 1
                elif "dec" in method:
                    stats['WinsByDecision'] += 1
                    
            elif result == 'loss':
                stats['Losses'] += 1
                temp_win_streak = 0
                if not streak_broken:
                    current_lose_streak += 1
                    streak_broken = True
            elif result == 'draw':
                stats['Draws'] += 1
                temp_win_streak = 0
                streak_broken = True
                
        stats['CurrentWinStreak'] = current_win_streak
        stats['CurrentLoseStreak'] = current_lose_streak
        stats['LongestWinStreak'] = longest_win_streak
                
        browser.close()
        return stats

def run_scraper_job():
    """Main execution function for the scheduled cron job."""
    logger.info("Starting scheduled UFC scraper job...")
    start_time = datetime.now()
    
    scraper = UFCStatsScraper()
    
    try:
        with sync_playwright() as p:
            # 1. Scrape Events
            upcoming_events = scraper.scrape_events(p, scraper.upcoming_url, "UPCOMING")
            completed_events = scraper.scrape_events(p, scraper.completed_url, "COMPLETED")
            
            # Process the top 7 events (5 Upcoming + 2 Completed so the previous completed card stays accurate during live events)
            events_to_process = upcoming_events[:5] + completed_events[:2]
            logger.info(f"Scraped {len(upcoming_events) + len(completed_events)} total events. Processing {len(events_to_process)} events.")
            
            # --- Exact Event Start Time Merge (UFC.com primary, ESPN fallback) ---
            apply_exact_event_times(events_to_process)
            # --------------------------------------------------------------------
            
            fights_updated = 0
            for recent_event in events_to_process:
                # 1. Scrape fight card first to determine true event status
                fights = scraper.scrape_fight_card(p, recent_event['url'], recent_event['status'])
                logger.info(f"Scraped {len(fights)} fights for {recent_event['name']}")
                
                # Determine if the event is truly completed by checking the main event
                if recent_event['status'] == "COMPLETED" and fights:
                    # main event is the first fight
                    if not fights[0].get('resultWinner'):
                        # Main event not finished, so event is still upcoming/live
                        recent_event['status'] = "UPCOMING"
                
                # 2. Post the event to get the database ID
                saved_events = scraper.api_client.post_events([recent_event])
                db_event_id = None
                if saved_events and isinstance(saved_events, list) and len(saved_events) > 0:
                    db_event_id = saved_events[0].get('id')
                
                # 3. Post fights
                if db_event_id:
                    for f in fights:
                        f['eventId'] = db_event_id
                
                fights_updated += len(fights)
                scraper.api_client.post_fights(fights)
                
                # 3. For ML completeness, scrape the fighters in the first fight
                if fights:
                    first_fight = fights[0]
                    f1_stats = scraper.scrape_fighter_stats(p, first_fight['fighter1Url'])
                    f2_stats = scraper.scrape_fighter_stats(p, first_fight['fighter2Url'])
                    logger.info(f"Fighter 1 Stats: {f1_stats}")
                    logger.info(f"Fighter 2 Stats: {f2_stats}")
            
            # --- 4. Update the Active Fighter Roster ---
            from scraper.roster_scraper import scrape_and_update_roster
            scrape_and_update_roster(p)
            # -------------------------------------------
        
        end_time = datetime.now()
        logger.info(f"Scraper job completed successfully in {end_time - start_time}")
        scraper.api_client.post_logs({
            "startedAt": start_time.isoformat() + "Z",
            "completedAt": end_time.isoformat() + "Z",
            "eventsFound": len(events_to_process) if 'events_to_process' in locals() else 0,
            "fightsUpdated": fights_updated,
            "status": "COMPLETED",
            "errorMessage": None
        })
        
    except Exception as e:
        logger.error(f"Scraper job failed: {e}", exc_info=True)
        end_time = datetime.now()
        scraper.api_client.post_logs({
            "startedAt": start_time.isoformat() + "Z",
            "completedAt": end_time.isoformat() + "Z",
            "eventsFound": 0,
            "fightsUpdated": 0,
            "status": "FAILED",
            "errorMessage": str(e)
        })

def run_historical_scraper_job():
    """Main execution function for a one-off historical scrape."""
    logger.info("Starting historical UFC scraper job...")
    start_time = datetime.now()
    
    scraper = UFCStatsScraper()
    
    try:
        with sync_playwright() as p:
            completed_events = scraper.scrape_events(p, scraper.completed_url, "COMPLETED")
            logger.info(f"Scraped {len(completed_events)} historical events.")
            
            fights_updated = 0
            
            for idx, event in enumerate(completed_events):
                logger.info(f"Processing event {idx + 1}/{len(completed_events)}: {event['name']}")
                
                saved_events = scraper.api_client.post_events([event])
                db_event_id = None
                if saved_events and isinstance(saved_events, list) and len(saved_events) > 0:
                    db_event_id = saved_events[0].get('id')
                
                if db_event_id:
                    fights = scraper.scrape_fight_card(p, event['url'], "COMPLETED")
                    logger.info(f"  Scraped {len(fights)} fights.")
                    
                    for f in fights:
                        f['eventId'] = db_event_id
                            
                    fights_updated += len(fights)
                    scraper.api_client.post_fights(fights)
                else:
                    logger.warning(f"  Failed to save event {event['name']} to DB, skipping fights.")
                
                # Sleep briefly to be nice to the target server
                time.sleep(1)
                
        end_time = datetime.now()
        logger.info(f"Historical scrape completed successfully in {end_time - start_time}! Processed {len(completed_events)} events and {fights_updated} fights.")
    except Exception as e:
        logger.error(f"Historical scraper job failed: {e}", exc_info=True)


def run_live_scraper_job(event_name: Optional[str] = None):
    """Lightweight single-event live scrape used as fallback when ESPN live polling fails."""
    if not _live_scrape_lock.acquire(blocking=False):
        logger.info("Live scraper job already running; skipping overlapping trigger.")
        return

    logger.info(f"Starting lightweight live UFC scraper job (event_name={event_name})...")
    start_time = datetime.now()
    scraper = UFCStatsScraper()

    try:
        with sync_playwright() as p:
            upcoming_events = scraper.scrape_events(p, scraper.upcoming_url, "UPCOMING")
            completed_events = scraper.scrape_events(p, scraper.completed_url, "COMPLETED")
            candidates = upcoming_events[:5] + completed_events[:2]

            target_event = None
            if event_name:
                # 1. Exact case-insensitive match
                for ev in candidates:
                    if ev.get('name', '').strip().lower() == event_name.strip().lower():
                        target_event = ev
                        break
                # 2. Token / UFC number match
                if target_event is None:
                    for ev in candidates:
                        if _events_match(ev.get('name', ''), event_name):
                            target_event = ev
                            break

            # 3. Fallback: pick event closest to today (within 36 hours)
            if target_event is None:
                now_utc = datetime.now(timezone.utc)
                best_diff = None
                for ev in candidates:
                    if not ev.get('eventDate'):
                        continue
                    try:
                        ev_dt = datetime.strptime(ev['eventDate'][:10], "%Y-%m-%d").replace(tzinfo=timezone.utc)
                        diff_hours = abs((now_utc - ev_dt).total_seconds()) / 3600.0
                        if diff_hours <= 36 and (best_diff is None or diff_hours < best_diff):
                            best_diff = diff_hours
                            target_event = ev
                    except Exception:
                        continue

            if target_event is None:
                logger.info("No matching active event found on UFCStats for live scrape.")
                return

            apply_exact_event_times([target_event])
            fights = scraper.scrape_fight_card(p, target_event['url'], target_event['status'])
            logger.info(f"Live scrape fetched {len(fights)} fights for {target_event['name']}")

            if fights:
                main_winner = fights[0].get('resultWinner')
                if main_winner:
                    target_event['status'] = "COMPLETED"
                elif target_event['status'] == "COMPLETED":
                    target_event['status'] = "UPCOMING"

            saved_events = scraper.api_client.post_events([target_event])
            db_event_id = None
            if saved_events and isinstance(saved_events, list) and len(saved_events) > 0:
                db_event_id = saved_events[0].get('id')

            if db_event_id:
                for f in fights:
                    f['eventId'] = db_event_id

            scraper.api_client.post_fights(fights)
            logger.info(f"Live scraper job finished for {target_event['name']} in {datetime.now() - start_time}")
    except Exception as e:
        logger.error(f"Live scraper job failed: {e}", exc_info=True)
        end_time = datetime.now()
        scraper.api_client.post_logs({
            "startedAt": start_time.isoformat() + "Z",
            "completedAt": end_time.isoformat() + "Z",
            "eventsFound": 0,
            "fightsUpdated": 0,
            "status": "FAILED",
            "errorMessage": f"[LIVE] {e}"
        })
    finally:
        _live_scrape_lock.release()
