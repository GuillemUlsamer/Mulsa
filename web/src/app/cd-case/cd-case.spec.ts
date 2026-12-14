import { ComponentFixture, TestBed } from '@angular/core/testing';
import { CdCase } from './cd-case';

describe('CdCase', () => {
  let component: CdCase;
  let fixture: ComponentFixture<CdCase>;

  beforeEach(async () => {
    await TestBed.configureTestingModule({
      imports: [CdCase],
    }).compileComponents();

    fixture = TestBed.createComponent(CdCase);
    component = fixture.componentInstance;
    await fixture.whenStable();
  });

  it('should create', () => {
    expect(component).toBeTruthy();
  });
});
