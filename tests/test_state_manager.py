from datetime import datetime
from pathlib import Path
import tempfile
import unittest
from zoneinfo import ZoneInfo

from brescia_waze.cifs.state_manager import StateManager, count_schedule_time_ranges
from brescia_waze.geo.osm_snapper import ResolvedSegment
from brescia_waze.models import DailySchedule, RawOrdinance, RoadMeasure

ROME = ZoneInfo("Europe/Rome")


class TestStateManager(unittest.TestCase):
    def _sample_segment(self) -> ResolvedSegment:
        return ResolvedSegment(
            street_name="Via Solferino",
            polyline="45.534120 10.215430 45.534510 10.216120 45.534890 10.216840",
            coords=[(45.53412, 10.21543), (45.53451, 10.21612), (45.53489, 10.21684)],
            direction="BOTH_DIRECTIONS",
            length_meters=140.0,
        )

    def test_freezes_starttime_for_active_closure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mgr = StateManager(Path(tmp))
            ord_obj = RawOrdinance(
                source_id="6262162",
                act_number="4188",
                act_year=2026,
                detail_url="https://albopretorio.comune.brescia.it/act/6262162",
            )
            m1 = RoadMeasure(
                street_name="Via Solferino",
                measure_type="ROAD_CLOSED",
                subtype="ROAD_CLOSED_CONSTRUCTION",
                start_datetime="2026-12-17T08:00:00+01:00",
                end_datetime="2026-12-22T18:00:00+01:00",
                short_description="Lavori - Ord. 4188/2026",
                confidence=0.95,
            )
            t1 = datetime(2026, 12, 17, 10, 0, 0, tzinfo=ROME)
            evs1 = mgr.upsert_measure(ord_obj, m1, [self._sample_segment()], 1, 0.95, now=t1)
            self.assertEqual(evs1[0].id, "BS-2026-4188-01")
            self.assertEqual(evs1[0].starttime, "2026-12-17T08:00:00+01:00")
            self.assertEqual(evs1[0].status, "active")

            # Next day: even if parser proposes a different starttime, active starttime MUST stay frozen
            m2 = m1.model_copy(
                update={
                    "start_datetime": "2026-12-18T09:00:00+01:00",
                    "end_datetime": "2026-12-24T18:00:00+01:00",
                }
            )
            t2 = datetime(2026, 12, 18, 7, 0, 0, tzinfo=ROME)
            evs2 = mgr.upsert_measure(ord_obj, m2, [self._sample_segment()], 1, 0.95, now=t2)
            self.assertEqual(evs2[0].id, "BS-2026-4188-01")
            self.assertEqual(evs2[0].starttime, "2026-12-17T08:00:00+01:00")
            self.assertEqual(evs2[0].endtime, "2026-12-24T18:00:00+01:00")

    def test_splits_over_150_schedule_ranges(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mgr = StateManager(Path(tmp))
            ord_obj = RawOrdinance(source_id="999", act_number="100", act_year=2026)
            m = RoadMeasure(
                street_name="Via Solferino",
                measure_type="ROAD_CLOSED",
                subtype="ROAD_CLOSED_CONSTRUCTION",
                start_datetime="2026-01-01T08:00:00+01:00",
                end_datetime="2026-09-01T18:00:00+02:00",
                schedules=[
                    DailySchedule(
                        days=[
                            "monday",
                            "tuesday",
                            "wednesday",
                            "thursday",
                            "friday",
                            "saturday",
                            "sunday",
                        ],
                        start_hhmm="08:00",
                        end_hhmm="18:00",
                    )
                ],
                short_description="Lavori lunghi - Ord. 100/2026",
                confidence=0.95,
            )
            evs = mgr.upsert_measure(
                ord_obj,
                m,
                [self._sample_segment()],
                1,
                0.95,
                now=datetime(2026, 1, 1, 7, 0, tzinfo=ROME),
            )
            self.assertGreaterEqual(len(evs), 2)
            for ev in evs:
                s_dt = datetime.fromisoformat(ev.starttime)
                e_dt = datetime.fromisoformat(ev.endtime)
                self.assertLessEqual(count_schedule_time_ranges(s_dt, e_dt, ev.schedule), 150)

    def test_prunes_expired_events_after_24h(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mgr = StateManager(Path(tmp))
            ord_obj = RawOrdinance(source_id="100", act_number="50", act_year=2026)
            m = RoadMeasure(
                street_name="Via Solferino",
                measure_type="ROAD_CLOSED",
                subtype="ROAD_CLOSED_CONSTRUCTION",
                start_datetime="2026-12-10T08:00:00+01:00",
                end_datetime="2026-12-11T18:00:00+01:00",
                short_description="Lavori - Ord. 50/2026",
                confidence=0.95,
            )
            mgr.upsert_measure(
                ord_obj,
                m,
                [self._sample_segment()],
                1,
                0.95,
                now=datetime(2026, 12, 10, 9, 0, tzinfo=ROME),
            )
            mgr.refresh_and_prune(now=datetime(2026, 12, 13, 12, 0, tzinfo=ROME))
            self.assertEqual(len(mgr.events), 0)

    def test_retry_osm_allows_reprocessing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mgr = StateManager(Path(tmp))
            o1 = RawOrdinance(source_id="101", act_number="10", act_year=2026)
            o2 = RawOrdinance(source_id="102", act_number="11", act_year=2026)
            mgr.mark_act_processed(o1, status="retry_osm")
            mgr.mark_act_processed(o2, status="review")
            self.assertFalse(mgr.is_act_processed("101"))
            self.assertTrue(mgr.is_act_processed("102"))

    def test_manual_overrides_suppress_reverse_direction_and_pedestrian(self) -> None:
        import json

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            (state_dir / "manual_overrides.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "wme_pedestrian_streets": ["Via Dieci Giornate"],
                        "event_overrides": {
                            "BS-2026-10-01": {"suppress": True, "reason": "Errata"},
                            "BS-2026-11-01": {
                                "reverse_polyline": True,
                                "direction": "ONE_DIRECTION",
                                "reason": "Invertito verso",
                            },
                        },
                    }
                ),
                encoding="utf-8",
            )
            mgr = StateManager(state_dir)
            o1 = RawOrdinance(source_id="1", act_number="10", act_year=2026)
            o2 = RawOrdinance(source_id="2", act_number="11", act_year=2026)
            o3 = RawOrdinance(source_id="3", act_number="12", act_year=2026)
            m_base = RoadMeasure(
                street_name="Via Solferino",
                measure_type="ROAD_CLOSED",
                subtype="ROAD_CLOSED_CONSTRUCTION",
                start_datetime="2026-12-20T08:00:00+01:00",
                end_datetime="2026-12-30T18:00:00+01:00",
                short_description="Lavori",
                confidence=0.9,
            )
            now_dt = datetime(2026, 12, 21, 9, 0, tzinfo=ROME)
            mgr.upsert_measure(o1, m_base, [self._sample_segment()], 1, 0.9, now=now_dt)
            mgr.upsert_measure(o2, m_base, [self._sample_segment()], 1, 0.9, now=now_dt)
            ped_seg = ResolvedSegment(
                street_name="Via Dieci Giornate",
                polyline=self._sample_segment().polyline,
                coords=self._sample_segment().coords,
                direction="ONE_DIRECTION",
                length_meters=140.0,
            )
            mgr.upsert_measure(o3, m_base.model_copy(update={"street_name": "Via Dieci Giornate"}), [ped_seg], 1, 0.9, now=now_dt)

            active = mgr.active_feed_events(now=now_dt)
            self.assertEqual([e.id for e in active], ["BS-2026-11-01"])
            self.assertEqual(active[0].direction, "ONE_DIRECTION")
            self.assertTrue(active[0].polyline.startswith("45.534890 10.216840"))

            statuses = {e.id: sup for e, sup, _ in mgr.non_expired_events_with_override_status(now=now_dt)}
            self.assertEqual(
                statuses,
                {"BS-2026-10-01": True, "BS-2026-11-01": False, "BS-2026-12-01": True},
            )


if __name__ == "__main__":
    unittest.main()
