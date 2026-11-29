import { Routes, Route, Navigate } from 'react-router-dom';
import CompanyManagerLayout from './CompanyManagerLayout';
import CompanyManagerOverview from './CompanyManagerOverview';
import CompanyManagerSection from './CompanyManagerSection';
import { ManagerParcels, ManagerCharters } from './ManagerServices';
import FleetQr from './FleetQr';
import FleetSettings from './FleetSettings';
import FleetDesk from './FleetDesk';
import FareTable from './FareTable';
import TimeBands from './TimeBands';
import StageBoard from '../company-operator/StageBoard';
import RoutePlanner from './RoutePlanner';
import ServiceTemplateManager from './ServiceTemplateManager';
import WeeklyReports from './WeeklyReports';

export default function CompanyManagerRoutes() {
  return (
    <Routes>
      <Route element={<CompanyManagerLayout />}>
        <Route index element={<CompanyManagerOverview />} />

        <Route
          path="companies"
          element={<CompanyManagerSection section="company" />}
        />

        <Route
          path="routes"
          element={<CompanyManagerSection section="routes" />}
        />

        <Route
          path="trips"
          element={<CompanyManagerSection section="trips" />}
        />

        <Route path="services" element={<ServiceTemplateManager />} />
        <Route path="reports" element={<WeeklyReports />} />

        <Route
          path="drivers"
          element={<CompanyManagerSection section="drivers" />}
        />

        <Route
          path="operators"
          element={<CompanyManagerSection section="operators" />}
        />

        <Route
          path="bookings"
          element={<CompanyManagerSection section="bookings" />}
        />

        <Route
          path="capacity"
          element={<CompanyManagerSection section="capacity" />}
        />

        <Route
          path="pricing"
          element={<CompanyManagerSection section="pricing" />}
        />

        <Route
          path="revenue"
          element={<CompanyManagerSection section="revenue" />}
        />

        <Route
          path="settings"
          element={<CompanyManagerSection section="settings" />}
        />

        <Route path="parcels" element={<ManagerParcels />} />
        <Route path="route-planner" element={<RoutePlanner />} />
        <Route path="fleet-qr" element={<FleetQr />} />
        <Route path="fleet-desk" element={<FleetDesk />} />
        <Route path="stage-queue" element={<div className="manager-queue-page"><StageBoard /></div>} />
        <Route path="queue-setup" element={<div className="manager-queue-page"><FleetSettings /><TimeBands /><FareTable /></div>} />

        <Route path="charters" element={<ManagerCharters />} />

        <Route
          path="*"
          element={<Navigate to="/company-manager" replace />}
        />
      </Route>
    </Routes>
  );
}
